import assert from "node:assert/strict";
import test from "node:test";

import { replay, consume } from "./review-projection.ts";

const row = { event: "ReviewRoundRecorded", run_id: "r", result: "findings" };
void test("a chunk resumes only the same source at its cursor", () => {
  const other = { ...row, run_id: "s", result: "clean" };
  const first = replay("one", 0, [row]);
  const full = replay("one", 0, [row, other]);
  assert.deepEqual(replay("one", 1, [other], first), full);
  assert.deepEqual(replay("two", 0, [other], first), replay("two", 0, [other]));
  assert.throws(() => replay("two", 1, [other], first));
  assert.throws(() => replay("one", 0, [other], first));
  assert.equal(consume('{"end":1}', first), null);
  assert.throws(() => consume('{"end":0}', first));
});

void test("rejects corrupt records without publishing a partial projection", () => {
  const initial = replay("one", 0, []);
  for (const bad of [
    null,
    {},
    { ...row, event: "self-review" },
    { ...row, result: "approved" },
    { ...row, run_id: "" },
    { ...row, schema: 1 },
  ]) {
    assert.throws(() => replay("one", 0, [row, bad], initial));
  }
  assert.deepEqual(initial, replay("one", 0, []));
});
