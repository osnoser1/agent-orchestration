import { Buffer } from "node:buffer";
import { spawn } from "node:child_process";
import { constants } from "node:os";
import process from "node:process";
import { fileURLToPath } from "node:url";

import { isRpcResponse } from "./contracts.ts";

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

function emitReply(raw: string): void {
  if (raw === "") return;
  let reply: unknown = null;
  try {
    reply = JSON.parse(raw);
    if (
      Array.isArray(reply) ? reply.length > 0 && reply.every(isRpcResponse) : isRpcResponse(reply)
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

export function dispatch(argv: string[]): number | undefined {
  if (
    argv.some(lossy) ||
    Object.getOwnPropertyNames(process.env).some(lossy) ||
    Object.entries(process.env).some(
      ([key, value]) => lossy(key) || value === undefined || lossy(value),
    )
  ) {
    console.error(
      "action: use UTF-8 arguments and environment without U+FFFD or run python3 skills/agent-orchestration/scripts/orch.py directly",
    );
    return 2;
  }
  const rpc = argv.length === 1 && argv[0] === "--rpc";
  const entry = rpc ? "../bridge.py" : "../../skills/agent-orchestration/scripts/orch.py";
  const path = fileURLToPath(new URL(entry, import.meta.url));
  const args = rpc ? [] : argv;
  const linux = process.platform === "linux";
  const supervisor = fileURLToPath(new URL("../wait-linux.sh", import.meta.url));
  const prefix = linux ? ["--noprofile", "--norc", "-p", supervisor, "python3"] : [];
  const child = spawn(linux ? "/bin/bash" : "python3", [...prefix, "-I", path, ...args], {
    env: process.env,
    stdio: ["inherit", rpc ? "pipe" : "inherit", "inherit"],
  });
  const forward = (signal: NodeJS.Signals): void => {
    child.kill(signal);
  };
  const signals: NodeJS.Signals[] = ["SIGINT", "SIGTERM", "SIGHUP"];
  for (const signal of signals) process.on(signal, forward);

  let output = "";
  child.stdout?.setEncoding("utf8").on("data", (chunk: string) => {
    output += chunk;
  });
  child.on("error", (error) => {
    console.error("Cannot run Python dispatcher:", error.message);
    process.exitCode = 1;
  });
  child.once("close", (code, signal) => {
    for (const name of signals) process.off(name, forward);
    if (process.exitCode === undefined) process.exitCode = exitStatus(code, signal);
    if (rpc && process.exitCode === 0) emitReply(output);
  });
  return undefined;
}
