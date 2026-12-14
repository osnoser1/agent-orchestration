import { Buffer } from "node:buffer";
import { readSync } from "node:fs";

import { envelopeByteBudget } from "./contracts.ts";
import { pythonRegex } from "./parity/regex.ts";

const runId = pythonRegex(String.raw`\A[A-Za-z0-9._:/-]+\Z`);
type Result = "findings" | "clean" | "regression" | "design-gap";
type Counts = Record<Result, number>;
type ReviewRoundRecorded = { event: "ReviewRoundRecorded"; run_id: string; result: Result };
type Projection = { source: string; cursor: number; counts: Counts };

function valid(value: unknown): value is ReviewRoundRecorded {
  if (typeof value !== "object" || value === null || Object.keys(value).length !== 3) return false;
  return (
    "event" in value &&
    value.event === "ReviewRoundRecorded" &&
    "run_id" in value &&
    typeof value.run_id === "string" &&
    runId.test(value.run_id) &&
    "result" in value &&
    (value.result === "clean" ||
      value.result === "findings" ||
      value.result === "regression" ||
      value.result === "design-gap")
  );
}

// The adapter has already collapsed updates in first-seen order for one ref.
export function replay(
  source: string,
  offset: number,
  chunk: readonly unknown[],
  previous?: Projection,
): Projection {
  const prior = previous?.source === source ? previous : undefined;
  if (offset !== (prior?.cursor ?? 0)) throw new Error("Discontinuous review stream");
  const counts = {
    ...(prior?.counts ?? { clean: 0, findings: 0, regression: 0, "design-gap": 0 }),
  };
  for (const row of chunk) {
    if (!valid(row)) throw new Error("Invalid review record");
    counts[row.result] += 1;
  }
  return { source, cursor: offset + chunk.length, counts };
}

export function consume(line: string, state: Projection): Projection | null {
  const row: unknown = JSON.parse(line);
  if (typeof row === "object" && row !== null && "end" in row) {
    if (Object.keys(row).length !== 1 || row.end !== state.cursor)
      throw new Error("Wrong record count");
    return null;
  }
  return replay(state.source, state.cursor, [row], state);
}

export function reviewStream(): Counts {
  const buffer = Buffer.alloc(envelopeByteBudget);
  let state = replay("stdin", 0, []);
  let length = 0;
  let complete = false;
  for (;;) {
    const n = readSync(0, buffer, length, buffer.length - length, null);
    if (n === 0) break;
    length += n;
    let start = 0;
    for (let i = 0; i < length; i += 1) {
      if (buffer[i] !== 10) continue;
      if (complete) throw new Error("Trailing review data");
      const next = consume(buffer.toString("utf8", start, i), state);
      complete = next === null;
      if (next !== null) state = next;
      start = i + 1;
    }
    buffer.copy(buffer, 0, start, length);
    length -= start;
    if (length === buffer.length) throw new Error("Oversized review record");
  }
  if (!complete || length !== 0) throw new Error("Incomplete review stream");
  return state.counts;
}
