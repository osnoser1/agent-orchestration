import { Buffer } from "node:buffer";
import { appendFileSync, existsSync, lstatSync, mkdirSync, readFileSync } from "node:fs";
import { createConnection, type Socket } from "node:net";
import { join } from "node:path";
import process from "node:process";
import { createInterface } from "node:readline";

import { record } from "./contracts.ts";
import { assets } from "./dispatcher.ts";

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
  if (Buffer.byteLength(path) > 96) throw new Error("Daemon socket path exceeds 96 bytes");
  if (!existsSync(dir)) {
    try {
      mkdirSync(dir, { mode: 0o700 });
    } catch (error) {
      if (!existsSync(dir)) throw error;
    }
  }
  const stat = lstatSync(dir);
  if (!stat.isDirectory() || stat.uid !== uid || (stat.mode & 0o777) !== 0o700)
    throw new Error("Unsafe daemon directory");
  return path;
}

function hello() {
  return {
    jsonrpc: "2.0",
    id: 0,
    method: "daemon.hello",
    engine_version: engineVersion,
    cwd: process.cwd(),
    assets: assets(),
  };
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
    const client = connect(path);
    socket = client;
    timer = setTimeout(() => client.destroy(new Error("Timeout")), timeout);
    const lines = createInterface({ input: client, crlfDelay: Infinity })[Symbol.asyncIterator]();
    client.write(
      JSON.stringify(hello()) + "\n" + raw.replaceAll("\n", " ").replaceAll("\r", " ") + "\n",
    );
    const handshake: unknown = JSON.parse((await lines.next()).value ?? "");
    if (
      !record(handshake) ||
      handshake.id !== 0 ||
      handshake.jsonrpc !== "2.0" ||
      !record(handshake.result) ||
      handshake.result.engine_version !== engineVersion
    )
      throw new Error("Handshake failed");

    const reply = await lines.next();
    if (reply.done !== true) return reply.value === "" ? "" : reply.value + "\n";
  } catch {
    // Transport failures share the same direct dispatch path.
  } finally {
    clearTimeout(timer);
    socket?.destroy();
  }
  if (path !== undefined) {
    try {
      appendFileSync(path + ".fallbacks", "1", { mode: 0o600 });
    } catch {
      /* A read-only runtime directory must not prevent local dispatch. */
    }
  }
  return undefined;
}
