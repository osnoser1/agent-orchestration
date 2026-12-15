import { Buffer } from "node:buffer";
import { readSync } from "node:fs";

import { envelopeByteBudget } from "./contracts.ts";
import { consume, replay } from "./review-projection.ts";
import type { Counts } from "./review-projection.ts";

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
