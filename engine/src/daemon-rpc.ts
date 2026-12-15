import { Buffer } from "node:buffer";
import { spawnSync } from "node:child_process";
import { readFileSync } from "node:fs";
import { homedir } from "node:os";
import { join, resolve } from "node:path";
import process from "node:process";

import { record } from "./contracts.ts";
import { bridge, dispatch, emitReply, lossy, lossyEnvironment } from "./dispatcher.ts";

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
    const { stdout } = spawnSync("python3", ["-I", "-B", bridge, "--settings"], {
      input,
      encoding: "utf8",
    });
    const parsed: unknown = JSON.parse(stdout);
    if (!Array.isArray(parsed)) return defaults;
    const mode: unknown = parsed[0];
    const idle: unknown = parsed[1];
    return {
      enabled: mode === "auto" || mode === "on",
      idle: typeof idle === "number" ? idle : Number.NaN,
    };
  } catch {
    return defaults;
  }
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
