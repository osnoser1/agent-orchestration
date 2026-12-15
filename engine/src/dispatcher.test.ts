import assert from "node:assert/strict";
import { constants } from "node:os";
import test from "node:test";

import { exitStatus } from "./exit-status.ts";

await test("every OS signal name and numeric wait status keeps its number", () => {
  for (const [name, number] of Object.entries(constants.signals)) {
    assert.equal(exitStatus(null, name), 128 + number);
  }
  for (let number = 1; number <= 64; number++) {
    assert.equal(exitStatus(null, number), 128 + number);
    assert.equal(exitStatus(128 + number, null), 128 + number);
  }
  assert.equal(exitStatus(0, null), 0);
  assert.equal(exitStatus(7, null), 7);
  assert.equal(exitStatus(null, null), 1);
  assert.equal(exitStatus(null, "unknown"), 1);
});
