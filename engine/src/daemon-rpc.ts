import { Buffer } from "node:buffer";
import { readFileSync } from "node:fs";
import { homedir } from "node:os";
import { join, resolve } from "node:path";
import process from "node:process";

import { record } from "./contracts.ts";
import { dispatch, emitReply, lossy, lossyEnvironment } from "./dispatcher.ts";

// Keep the off-mode path free of daemon-only modules.
export const assets = (): string =>
  resolve(
    process.env.AGENT_ORCHESTRATION_ASSETS ??
      join(homedir(), ".config/agent-orchestration/assets.yaml"),
  );

export async function settings(server = false): Promise<{
  enabled: boolean;
  idle: number;
  capacity: number;
  delay: number;
  durable: boolean;
  port?: number;
}> {
  const defaults = { enabled: false, idle: 1800, capacity: 4096, delay: 2, durable: false };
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
    const { parsedSettings } = await import("./daemon-settings.ts");
    return parsedSettings(input);
  } catch (error) {
    if (
      server &&
      error instanceof Error &&
      error.message.includes("action: set preferences.daemon.")
    )
      throw error;
    return defaults;
  }
}

// A lost reply can follow a committed write. Keep unkeyed mutations local.
function retryable(request: unknown): boolean {
  if (Array.isArray(request)) return request.every(retryable);
  if (!record(request) || request.method !== "mutate") return true;
  return keyed(request);
}

export function keyed(request: unknown): boolean {
  if (!record(request) || request.method !== "mutate") return false;
  const params = request.params;
  if (!record(params) || !Array.isArray(params.argv)) return false;
  return params.argv.some(
    (arg: unknown) =>
      typeof arg === "string" &&
      (arg === "--idempotency-key" || arg.startsWith("--idempotency-key=")),
  );
}

export async function rpcDispatch(): Promise<number | undefined> {
  if (!(await settings()).enabled || lossyEnvironment()) return dispatch(["--rpc"]);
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
