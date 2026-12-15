import { Buffer } from "node:buffer";
import { type ChildProcess, spawn, spawnSync } from "node:child_process";
import { readFileSync } from "node:fs";
import { constants, homedir } from "node:os";
import { join, resolve } from "node:path";
import process from "node:process";
import { fileURLToPath } from "node:url";

import { isRpcResponse, record } from "./contracts.ts";

export const bridge = fileURLToPath(new URL("../bridge.py", import.meta.url));
export const assets = (): string =>
  resolve(
    process.env.AGENT_ORCHESTRATION_ASSETS ??
      join(homedir(), ".config/agent-orchestration/assets.yaml"),
  );

export function settings(server = false): { enabled: boolean; idle: number } {
  const defaults = { enabled: false, idle: 1800 };
  if (process.env.AO_NO_DAEMON === "1") return defaults;
  try {
    const input = readFileSync(assets(), "utf8");
    if (
      !input.includes("daemon") ||
      (!server &&
        !input.split("\n").some((line) => {
          if (!line.slice(0, line.indexOf(":")).includes("mode")) return false;
          const value = line.slice(line.indexOf(":") + 1).trimStart();
          return (
            value.startsWith("on") ||
            value.startsWith("auto") ||
            value.startsWith('"') ||
            value.startsWith("'")
          );
        }))
    )
      return defaults;
    const { stdout } = spawnSync("python3", ["-I", bridge, "--settings"], {
      input,
      encoding: "utf8",
    });
    const parsed: unknown = JSON.parse(stdout);
    if (!Array.isArray(parsed)) return defaults;
    const mode: unknown = parsed[0];
    const idle: unknown = parsed[1];
    return {
      enabled: mode === "auto" || mode === "on",
      idle: typeof idle === "number" ? idle : defaults.idle,
    };
  } catch {
    return defaults;
  }
}

export function exitStatus(code: number | null, signal: string | number | null): number {
  if (signal === null) return code ?? 1;
  const numbers: Readonly<Record<string, number>> = constants.signals;
  const number = typeof signal === "number" ? signal : numbers[signal];
  return typeof number === "number" && number > 0 ? 128 + number : 1;
}

function recoverId(reply: unknown): string | number | null {
  if (typeof reply !== "object" || reply === null || !("id" in reply)) return null;
  const id = reply.id;
  if (typeof id === "string") return id;
  return typeof id === "number" && Number.isFinite(id) && Math.abs(id) <= Number.MAX_SAFE_INTEGER
    ? id
    : null;
}

function daemonReply(value: unknown): boolean {
  return (
    record(value) &&
    value.jsonrpc === "2.0" &&
    "id" in value &&
    record(value.result) &&
    Number.isInteger(value.result.pid) &&
    typeof value.result.engine_version === "string"
  );
}

function emitReply(raw: string, daemon = false): void {
  if (raw === "") return;
  let reply: unknown = null;
  try {
    reply = JSON.parse(raw);
    if (
      Array.isArray(reply)
        ? reply.length > 0 && reply.every(isRpcResponse)
        : isRpcResponse(reply) || (daemon && daemonReply(reply))
    ) {
      process.stdout.write(raw);
      return;
    }
  } catch {
    reply = null;
  }
  const error = {
    code: -32603,
    message: "Invalid dispatcher reply. The command may have run. Check history before retrying.",
  };
  process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id: recoverId(reply), error }) + "\n");
  process.exitCode = 1;
}

function lossy(value: string): boolean {
  return value.includes("\uFFFD") || Buffer.from(value, "utf8").toString("utf8") !== value;
}

function lossyEnvironment(): boolean {
  return (
    Object.getOwnPropertyNames(process.env).some(lossy) ||
    Object.entries(process.env).some(
      ([key, value]) => lossy(key) || value === undefined || lossy(value),
    )
  );
}

export function dispatch(argv: string[], input?: Buffer): number | undefined {
  if (argv.some(lossy) || lossyEnvironment()) {
    console.error(
      "action: use UTF-8 arguments and environment without U+FFFD or run python3 skills/agent-orchestration/scripts/orch.py directly",
    );
    return 2;
  }
  const rpc = argv.length === 1 && argv[0] === "--rpc";
  const args = rpc ? ["-I", bridge] : ["-I", bridge, "--cli", ...argv];
  const signals: NodeJS.Signals[] = ["SIGINT", "SIGTERM", "SIGHUP"];
  let child: ChildProcess | undefined;
  let cancelled: number | undefined;
  const forward = (signal: NodeJS.Signals): void => {
    if (child === undefined) cancelled ??= exitStatus(null, signal);
    else child.kill(signal);
  };
  const cleanup = (): void => {
    for (const name of signals) process.off(name, forward);
  };
  for (const signal of signals) process.on(signal, forward);
  const start = (): void => {
    if (cancelled !== undefined) {
      cleanup();
      process.exitCode = cancelled;
      return;
    }
    try {
      child = spawn("python3", args, {
        env: process.env,
        stdio: [input ? "pipe" : "inherit", rpc ? "pipe" : "inherit", "inherit"],
      });
    } catch (error) {
      cleanup();
      spawnFailure(rpc, error);
      return;
    }
    if (input) {
      child.stdin?.on("error", () => {
        /* Child exit determines the command status. */
      });
      child.stdin?.end(input);
    }
    readChild(child, rpc, cleanup);
  };
  setImmediate(() => setImmediate(start));
  return undefined;
}

function spawnFailure(rpc: boolean, cause: unknown): void {
  console.error("Cannot run Python dispatcher:", cause instanceof Error ? cause.message : cause);
  if (rpc) {
    const error = { code: -32603, message: "Cannot start Python dispatcher" };
    process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id: null, error }) + "\n");
  }
  process.exitCode = 1;
}

function readChild(child: ChildProcess, rpc: boolean, cleanup: () => void): void {
  let output = "";
  child.stdout?.setEncoding("utf8").on("data", (chunk: string) => {
    output += chunk;
  });
  child.once("error", (error) => {
    spawnFailure(rpc && child.pid === undefined, error);
  });
  child.once("close", (code, signal) => {
    cleanup();
    if (process.exitCode === undefined) process.exitCode = exitStatus(code, signal);
    if (rpc && process.exitCode === 0) emitReply(output);
  });
}

// A lost reply can follow a committed write. Keep unkeyed mutations local.
function retryable(request: unknown): boolean {
  if (Array.isArray(request)) return request.every(retryable);
  if (!record(request) || request.method !== "mutate") return true;
  const params = request.params;
  if (!record(params) || !Array.isArray(params.argv)) return false;
  return params.argv.some(
    (arg: unknown) =>
      typeof arg === "string" &&
      (arg === "--idempotency-key" || arg.startsWith("--idempotency-key=")),
  );
}

export async function rpcDispatch(): Promise<number | undefined> {
  if (!settings().enabled || lossyEnvironment()) return dispatch(["--rpc"]);
  const chunks: Buffer[] = [];
  for await (const chunk of process.stdin) if (Buffer.isBuffer(chunk)) chunks.push(chunk);
  const input = Buffer.concat(chunks);
  const raw = input.toString("utf8");
  if (!lossy(raw)) {
    try {
      if (!retryable(JSON.parse(raw))) return dispatch(["--rpc"], input);
    } catch {
      return dispatch(["--rpc"], input);
    }
    const { remote } = await import("./daemon-client.ts");
    const reply = await remote(raw);
    if (reply !== undefined) {
      emitReply(reply, true);
      return process.exitCode === 1 ? 1 : 0;
    }
  }
  return dispatch(["--rpc"], input);
}
