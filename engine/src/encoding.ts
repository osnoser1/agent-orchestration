import { Buffer } from "node:buffer";
import { readSync } from "node:fs";

import { envelopeByteBudget, isEnvelopeV1, isEventV1 } from "./contracts.ts";
import { encodePage } from "./encode-page.ts";

export function contractStream(): string {
  const buffer = Buffer.alloc(envelopeByteBudget * 4);
  let length = 0;
  while (length < buffer.length) {
    const n = readSync(0, buffer, length, buffer.length - length, null);
    if (n === 0) break;
    length += n;
  }
  if (length === buffer.length) throw new Error("Oversized fixture");
  const value: unknown = JSON.parse(buffer.toString("utf8", 0, length));
  if (Array.isArray(value) && value.every(isEventV1)) return String(value.length) + "\n";
  if (
    typeof value === "object" &&
    value !== null &&
    "page" in value &&
    isEnvelopeV1(value.page) &&
    "signature" in value &&
    typeof value.signature === "string" &&
    "offset" in value &&
    typeof value.offset === "number"
  )
    return encodePage(value.page, value.signature, value.offset);
  throw new Error("Invalid contract");
}
