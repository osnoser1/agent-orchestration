import assert from "node:assert/strict";
import test from "node:test";

import events from "../contracts/events-v1.json" with { type: "json" };
import wire from "../contracts/wire-v1.json" with { type: "json" };
import { decodeEnvelopeV1 } from "../tooling/decode-envelope.ts";
import { pythonJson, type Json } from "../tooling/parity/json.ts";
import { envelopeByteBudget, isEventV1, isRpcResponse } from "./contracts.ts";
import { encodePage } from "./encode-page.ts";

function isJson(value: unknown): value is Json {
  if (
    value === null ||
    typeof value === "string" ||
    typeof value === "boolean" ||
    typeof value === "number"
  )
    return true;
  if (Array.isArray(value)) return value.every(isJson);
  return typeof value === "object" && Object.values(value).every(isJson);
}

void test("schema-1 board page preserves UTF-8, data and its cursor", () => {
  assert.equal(wire.byte_budget, envelopeByteBudget);
  const page = decodeEnvelopeV1(wire.page_stdout);
  assert.equal(page.truncated, true);
  assert.ok(page.next_cursor !== null && page.next_cursor !== "");
  assert.deepEqual(page.data, { plans: [{ plan: "a" }] });
  const parsed: unknown = JSON.parse(wire.page_stdout);
  assert.ok(isJson(parsed));
  assert.equal(
    pythonJson(parsed, { ensureAscii: false, separators: [",", ":"] }) + "\n",
    wire.page_stdout,
  );
  // Same character count as the remaining bytes, but twice as many UTF-8 bytes.
  assert.throws(
    () => decodeEnvelopeV1(wire.page_stdout.padEnd(envelopeByteBudget, "é")),
    RangeError,
  );
  assert.throws(
    () => decodeEnvelopeV1(wire.page_stdout.replace("next_cursor", "nextCursor")),
    TypeError,
  );
});

void test("the final board page preserves metadata truncation without a cursor", () => {
  const page = decodeEnvelopeV1(wire.page_stdout);
  page.next_cursor = null;
  for (const truncated of [true, false]) {
    page.truncated = truncated;
    const result = decodeEnvelopeV1(encodePage(page, "0123456789abcdef", 0));
    assert.deepEqual(result, page);
  }
});

void test("dispatcher fixtures cover plain, structured, error, batch and notification replies", () => {
  for (const { response } of wire.rpc) {
    if (response === null) continue;
    for (const reply of Array.isArray(response) ? response : [response]) {
      assert.ok(isRpcResponse(reply), JSON.stringify(reply));
    }
  }
  assert.equal(
    isRpcResponse({ jsonrpc: "2.0", id: 1, result: { status: 0, stderr: "", output: {} } }),
    false,
  );
  assert.equal(
    isRpcResponse({ jsonrpc: "2.0", id: 1, error: { code: -32600, message: "bad" }, result: {} }),
    false,
  );
});

void test("eight domain events round-trip the Python ledger line encoding", () => {
  const kinds = new Set<string>();
  for (const line of events) {
    const event: unknown = JSON.parse(line);
    assert.ok(isEventV1(event), line);
    assert.equal(pythonJson(event, { separators: [",", ":"] }) + "\n", line);
    kinds.add(event.event);
    assert.equal(isEventV1({ ...event, schema: 2 }), false);
    assert.equal(isEventV1({ ...event, data: {} }), false);
  }
  assert.equal(kinds.size, 8);
  assert.equal(isEventV1({ schema: 1, event: "__proto__", data: {} }), false);
});
