import { spawn } from "node:child_process";
import { constants } from "node:os";
import process from "node:process";
import { fileURLToPath } from "node:url";

import { isRpcResponse } from "./contracts.ts";

function emitReply(raw: string): void {
  if (raw === "") return;
  const reply: unknown = JSON.parse(raw);
  if (
    Array.isArray(reply) ? reply.length === 0 || !reply.every(isRpcResponse) : !isRpcResponse(reply)
  )
    throw new Error("Invalid Python dispatcher reply");
  process.stdout.write(raw);
}

export function dispatch(argv: string[]): void {
  const rpc = argv.length === 1 && argv[0] === "--rpc";
  const entry = rpc ? "../bridge.py" : "../../skills/agent-orchestration/scripts/orch.py";
  const path = fileURLToPath(new URL(entry, import.meta.url));
  const args = rpc ? [] : argv;
  const child = spawn("python3", ["-I", path, ...args], {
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
    if (process.exitCode === undefined)
      process.exitCode = signal === null ? (code ?? 1) : 128 + constants.signals[signal];
    if (rpc && process.exitCode === 0) emitReply(output);
  });
}
