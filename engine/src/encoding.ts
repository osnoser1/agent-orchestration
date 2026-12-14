import { Buffer } from "node:buffer";
import { readSync } from "node:fs";

import { envelopeByteBudget, isEnvelopeV1, isEventV1, type EnvelopeV1 } from "./contracts.ts";

function encode(page: EnvelopeV1): string {
  return JSON.stringify(page) + "\n";
}

// The Python board producer supplies the snapshot signature. This encoder owns
// the byte boundary and the offset of the next unconsumed row.
export function encodePage(page: EnvelopeV1, signature: string, offset: number): string {
  const plans: unknown = page.data.plans;
  if (
    !Array.isArray(plans) ||
    !Number.isSafeInteger(offset) ||
    offset < 0 ||
    offset >= plans.length
  )
    throw new Error("Invalid page");
  const rows: unknown[] = [];
  const result: EnvelopeV1 = {
    schema: 1,
    ok: page.ok,
    decision: page.decision,
    warnings: page.warnings,
    data: { ...page.data, plans: rows },
    truncated: true,
    next_cursor: "p" + String(plans.length) + "-" + signature,
  };
  if (!isEnvelopeV1(result)) throw new Error("Invalid signature");
  for (let i = offset; i < plans.length; i += 1) {
    const plan: unknown = plans[i];
    if (
      typeof plan !== "object" ||
      plan === null ||
      !("plan" in plan) ||
      typeof plan.plan !== "string"
    )
      throw new Error("Invalid plan");
    rows.push(plan);
    if (Buffer.byteLength(encode(result)) > envelopeByteBudget) {
      rows.pop();
      if (rows.length > 0) break;
      rows.push({ plan: plan.plan, omitted: true });
      if (Buffer.byteLength(encode(result)) > envelopeByteBudget)
        throw new Error("Oversized plan identifier");
      break;
    }
  }
  const end = offset + rows.length;
  const more = end < plans.length;
  result.truncated = more || rows.some(omitted);
  result.next_cursor = more ? "p" + String(end) + "-" + signature : null;
  return encode(result);
}

function omitted(row: unknown): boolean {
  return typeof row === "object" && row !== null && "omitted" in row && row.omitted === true;
}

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
