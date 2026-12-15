import { Buffer } from "node:buffer";
import { createHash, randomUUID } from "node:crypto";
import {
  closeSync,
  constants,
  fstatSync,
  openSync,
  unlinkSync,
  writeSync,
  existsSync,
  lstatSync,
  mkdirSync,
  readFileSync,
  realpathSync,
  statSync,
} from "node:fs";
import { createConnection, type Socket } from "node:net";
import { join } from "node:path";
import process from "node:process";

import { record, isRpcResponse } from "./contracts.ts";
import { frames, maxRequest, FrameOverflow } from "./daemon-frames.ts";
import { assets } from "./daemon-rpc.ts";
import { daemonReply } from "./dispatcher.ts";

export const engineRoot = realpathSync(new URL("../", import.meta.url));
export function directoryId(path: string): string {
  const { dev, ino } = statSync(path, { bigint: true });
  return `${dev}:${ino}`;
}
export const engineId = directoryId(engineRoot);
export const scriptsRoot = join(engineRoot, "../skills/agent-orchestration/scripts");
export const scriptsId = directoryId(scriptsRoot);
export const engineVersion = readFileSync(
  new URL("../../skills/agent-orchestration/SKILL.md", import.meta.url),
  "utf8",
)
  .split('version: "')[1]
  ?.split('"')[0];
if (engineVersion === undefined || engineVersion === "") throw new Error("Missing engine version");
export function socketPath(): string {
  const uid = process.getuid?.();
  if (uid === undefined) throw new Error("Unix user required");
  const runtime = process.env.XDG_RUNTIME_DIR;
  const dir = runtime !== undefined && runtime !== "" ? join(runtime, "ao") : `/tmp/ao-${uid}`;
  const path = join(dir, "d.sock");
  if (Buffer.byteLength(path) > 96)
    throw new Error(
      "Daemon socket path exceeds 96 bytes; action: set XDG_RUNTIME_DIR to a shorter private directory",
    );
  if (!existsSync(dir)) {
    try {
      mkdirSync(dir, { mode: 0o700 });
    } catch (error) {
      if (!existsSync(dir)) throw error;
    }
  }
  const stat = lstatSync(dir);
  if (!stat.isDirectory() || stat.uid !== uid)
    throw new Error(
      `Unsafe daemon directory ${dir}; action: set XDG_RUNTIME_DIR to a private directory with a user-owned 0700 ao subdirectory`,
    );
  if ((stat.mode & 0o777) !== 0o700)
    throw new Error(`Unsafe daemon directory ${dir}; action: chmod 700 ${dir}`);
  return path;
}

// Observe creation permissions without changing the process-wide mask.
function creationMode(path: string): number {
  if (process.platform === "linux") {
    const mask = readFileSync("/proc/self/status", "utf8").split("Umask:")[1]?.split("\n")[0];
    if (mask !== undefined) return 0o777 & ~Number.parseInt(mask.trim(), 8);
  }
  const probe = path + "." + randomUUID();
  const fd = openSync(probe, "wx", 0o777);
  try {
    unlinkSync(probe);
    return fstatSync(fd).mode & 0o777;
  } finally {
    closeSync(fd);
  }
}

function countFallback(path: string): void {
  const fd = openSync(path + ".fallbacks", constants.O_CREAT | constants.O_WRONLY, 0o600);
  try {
    const offset = fstatSync(fd).size;
    if (offset < 65535) writeSync(fd, "1", offset);
  } finally {
    closeSync(fd);
  }
}

export function contextDigest(path: string): string {
  const env = Object.keys(process.env)
    .filter((key) => !["_", "SHLVL", "OLDPWD", "PWD"].includes(key))
    .sort()
    .map((key) => [key, process.env[key]]);
  return createHash("sha256")
    .update(JSON.stringify([env, creationMode(path)]))
    .digest("hex");
}

function hello(path: string) {
  return {
    jsonrpc: "2.0",
    id: 0,
    method: "daemon.hello",
    engine_version: engineVersion,
    engine_id: engineId,
    scripts_id: scriptsId,
    engine_root: engineRoot,
    cwd: process.cwd(),
    context: contextDigest(path),
    assets: assets(),
  };
}

function validReply(raw: string, line: string): boolean {
  const request: unknown = JSON.parse(raw);
  if (line === "")
    return Array.isArray(request)
      ? request.length > 0 && request.every((item: unknown) => record(item) && !("id" in item))
      : record(request) && !("id" in request);
  const reply: unknown = JSON.parse(line);
  if (Array.isArray(request) && request.length > 0)
    return Array.isArray(reply) && reply.length > 0 && reply.every(isRpcResponse);
  return (
    record(reply) &&
    (isRpcResponse(reply) || daemonReply(reply)) &&
    reply.id === (record(request) ? (request.id ?? null) : null)
  );
}

export async function remote(
  raw: string,
  connect = createConnection,
  timeout = 5000,
): Promise<string | undefined> {
  let socket: Socket | undefined;
  let timer: NodeJS.Timeout | undefined;
  let path: string | undefined;
  try {
    path = socketPath();
    if (Buffer.byteLength(raw) > maxRequest) throw new FrameOverflow();
    const greeting = JSON.stringify(hello(path));
    const client = connect(path);
    socket = client;
    timer = setTimeout(() => client.destroy(new Error("Timeout")), timeout);
    const lines = frames(client);
    client.write(greeting + "\n" + raw.replaceAll("\n", " ").replaceAll("\r", " ") + "\n");
    const handshake: unknown = JSON.parse((await lines.next()).value ?? "");
    if (
      !record(handshake) ||
      handshake.id !== 0 ||
      handshake.jsonrpc !== "2.0" ||
      !record(handshake.result) ||
      handshake.result.engine_version !== engineVersion ||
      handshake.result.engine_id !== engineId ||
      handshake.result.scripts_id !== scriptsId ||
      handshake.result.engine_root !== engineRoot
    )
      throw new Error("Handshake failed");

    const reply = await lines.next();
    if (reply.done !== true && validReply(raw, reply.value))
      return reply.value === "" ? "" : reply.value + "\n";
  } catch {
    // Transport failures share the same direct dispatch path.
  } finally {
    clearTimeout(timer);
    socket?.destroy();
  }
  if (path !== undefined) {
    try {
      countFallback(path);
    } catch {
      /* A read-only runtime directory must not prevent local dispatch. */
    }
  }
  return undefined;
}
