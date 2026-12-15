import { Buffer } from "node:buffer";

import { envelopeByteBudget, isEnvelopeV1, type EnvelopeV1 } from "../src/contracts.ts";

export function decodeEnvelopeV1(stdout: string, budget = envelopeByteBudget): EnvelopeV1 {
  if (Buffer.byteLength(stdout, "utf8") > budget)
    throw new RangeError("Envelope exceeds its UTF-8 byte budget");
  const value: unknown = JSON.parse(stdout);
  if (!isEnvelopeV1(value)) throw new TypeError("Invalid schema-1 envelope");
  return value;
}
