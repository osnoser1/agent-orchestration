import { Buffer } from "node:buffer";
import { readSync } from "node:fs";
import process from "node:process";

import { dispatch } from "./dispatcher.ts";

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

function main(): number | undefined {
  if (process.platform === "win32") {
    console.error("Windows is not supported; supported platforms are Linux and macOS");
    return 2;
  }
  if (process.argv[2] !== "hook") {
    dispatch(process.argv.slice(2));
    return undefined;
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

process.exitCode = main();
