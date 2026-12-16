import { Buffer } from "node:buffer";
import { readSync } from "node:fs";
import process from "node:process";

import { dispatch } from "./dispatcher.ts";
import { contractStream } from "./encoding.ts";
import { reviewStream } from "./reviews.ts";

const hookUsage = "usage: python3 -S orch.py hook probe < event.json";
const probeLimit = 16_384;

function probe(): number {
  // UTF-8 uses at most four bytes per code point. Read one extra character
  // so that input past the Python probe's limit cannot be accepted.
  const input = Buffer.alloc(4 * (probeLimit + 1));
  let length = 0;
  try {
    while (length < input.length) {
      const count = readSync(0, input, length, input.length - length, null);
      if (count === 0) break;
      length += count;
    }
    const payload = input.toString("utf8", 0, length);
    if (Array.from(payload).length > probeLimit) return 1;
    const value: unknown = JSON.parse(payload);
    return value !== null && typeof value === "object" && !Array.isArray(value) ? 0 : 1;
  } catch {
    return 1;
  }
}

function useDaemonClient(): boolean {
  return (
    process.argv.length === 3 && process.argv[2] === "--rpc" && process.env.AO_NO_DAEMON !== "1"
  );
}

export async function main(): Promise<number | undefined> {
  if (process.platform === "win32") {
    console.error("Windows is not supported; supported platforms are Linux and macOS");
    return 2;
  }
  if (process.argv.length === 2 && process.env.AO_INTERNAL_STREAM === "contracts") {
    try {
      process.stdout.write(contractStream());
      return 0;
    } catch {
      return 1;
    }
  }
  if (process.argv.length === 2 && process.env.AO_INTERNAL_STREAM === "reviews") {
    try {
      console.log(JSON.stringify(reviewStream()));
      return 0;
    } catch {
      return 1;
    }
  }
  if (process.argv.length === 2 && process.env.AO_INTERNAL_STREAM === "brief") {
    const { briefStream } = await import("./brief.ts");
    console.log(JSON.stringify(briefStream()));
    return 0;
  }
  if (process.argv.length === 2 && process.env.AO_INTERNAL_STREAM === "receipt") {
    const { receiptStream } = await import("./receipt.ts");
    console.log(JSON.stringify(await receiptStream()));
    return 0;
  }
  if (process.argv.length === 5 && process.env.AO_INTERNAL_STREAM === "ledger") {
    const { run } = await import("./index-store/session.ts");
    run();
    return 0;
  }
  if (useDaemonClient()) {
    const { rpcDispatch } = await import("./daemon-rpc.ts");
    return rpcDispatch();
  }
  if (process.argv[2] !== "hook") {
    return dispatch(process.argv.slice(2));
  }
  if (process.argv.length === 4) {
    const subcommand = process.argv[3];
    if (subcommand === "probe") return probe();
    if (subcommand === "-h" || subcommand === "--help") {
      console.log(hookUsage);
      console.log(
        "example: python3 skills/agent-orchestration/scripts/orch.py hook probe < event.json",
      );
      return 0;
    }
  }
  console.error(hookUsage);
  return 2;
}
