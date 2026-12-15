import { Buffer } from "node:buffer";
import type { Readable } from "node:stream";

export const maxRequest = 1024 * 1024;
export class FrameOverflow extends Error {}

// Only LF commits a frame. EOF can interrupt a worker or socket write.
export async function* frames(input: Readable, limit = Infinity): AsyncGenerator<string, void> {
  const parts: Buffer[] = [];
  let size = 0;
  for await (const chunk of input.iterator({ destroyOnReturn: false })) {
    if (!Buffer.isBuffer(chunk)) throw new Error("Expected binary stream");
    let start = 0;
    while (start < chunk.length) {
      const end = chunk.indexOf(10, start);
      const part = chunk.subarray(start, end < 0 ? chunk.length : end);
      size += part.length;
      if (size > limit) throw new FrameOverflow();
      parts.push(part);
      if (end < 0) break;
      yield (parts.length === 1 ? part : Buffer.concat(parts, size)).toString("utf8");
      parts.length = 0;
      size = 0;
      start = end + 1;
    }
  }
}
