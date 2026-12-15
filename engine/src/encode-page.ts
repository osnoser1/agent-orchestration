import { Buffer } from "node:buffer";

import { envelopeByteBudget, isEnvelopeV1, type EnvelopeV1 } from "./contracts.ts";

function encode(page: EnvelopeV1): string {
  return JSON.stringify(page) + "\n";
}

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
  result.truncated = page.truncated || more || rows.some(omitted);
  result.next_cursor = more ? "p" + String(end) + "-" + signature : null;
  return encode(result);
}

function omitted(row: unknown): boolean {
  return typeof row === "object" && row !== null && "omitted" in row && row.omitted === true;
}
