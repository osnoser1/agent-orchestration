import { Buffer } from "node:buffer";

import { isEntry } from "./fold.ts";

const limit = 16384;
const chunk = 12000;

export function frames(request: string, bytes: Buffer): string[] {
  const result: string[] = [];
  const count = Math.max(1, Math.ceil(bytes.length / chunk));
  for (let sequence = 0; sequence < count; sequence++) {
    const data = bytes.subarray(sequence * chunk, (sequence + 1) * chunk).toString("base64");
    const line = JSON.stringify({ version: 1, request, sequence, count, size: bytes.length, data });
    if (Buffer.byteLength(line) + 1 > limit) throw new RangeError("Oversized frame");
    result.push(line);
  }
  return result;
}

export function assemble(request: string, lines: string[]): Buffer {
  if (!lines.length) throw new Error("Missing frames");
  let size: unknown;
  return Buffer.concat(
    lines.map((line, sequence) => {
      if (Buffer.byteLength(line) + 1 > limit) throw new RangeError("Oversized frame");
      const frame: unknown = JSON.parse(line);
      if (!isEntry(frame)) throw new Error("Invalid envelope");
      if (sequence === 0) size = frame.size;
      if (
        Object.keys(frame).length !== 6 ||
        typeof size !== "number" ||
        !Number.isSafeInteger(size) ||
        size < 0 ||
        frame.size !== size ||
        Math.max(1, Math.ceil(size / chunk)) !== lines.length ||
        frame.version !== 1 ||
        frame.request !== request ||
        frame.sequence !== sequence ||
        frame.count !== lines.length ||
        typeof frame.data !== "string"
      )
        throw new Error("Invalid frame");
      const bytes = Buffer.from(frame.data, "base64");
      if (
        bytes.length !== Math.min(chunk, size - sequence * chunk) ||
        bytes.toString("base64") !== frame.data
      )
        throw new Error("Invalid data");
      return bytes;
    }),
  );
}
