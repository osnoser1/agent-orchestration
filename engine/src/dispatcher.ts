import { Buffer } from "node:buffer";
import { type ChildProcess, spawn } from "node:child_process";
import { constants } from "node:os";
import process from "node:process";
import { fileURLToPath } from "node:url";

import { isRpcResponse, record } from "./contracts.ts";

export const bridge = fileURLToPath(new URL("../bridge.py", import.meta.url));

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

export function daemonReply(value: unknown): boolean {
  return (
    record(value) &&
    value.jsonrpc === "2.0" &&
    "id" in value &&
    record(value.result) &&
    Number.isInteger(value.result.pid) &&
    typeof value.result.engine_version === "string"
  );
}

export function emitReply(raw: string, daemon = false): void {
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

export function lossy(value: string): boolean {
  return value.includes("\uFFFD") || Buffer.from(value, "utf8").toString("utf8") !== value;
}

export function lossyEnvironment(): boolean {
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
