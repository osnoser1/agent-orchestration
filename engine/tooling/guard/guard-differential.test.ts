import assert from "node:assert/strict";
import test from "node:test";

import { guard } from "./command.ts";
import base from "./guard-base.json" with { type: "json" };
import { commands } from "./shell.ts";

void test("guard and shell match cc772276 with fast-check seed 737", () => {
  for (const sample of base) {
    assert.equal(guard(sample.text), sample.allow, sample.text);
    assert.equal(guard(sample.text, true), sample.opted, sample.text);
    assert.deepEqual([...commands(sample.text)], sample.commands, sample.text);
  }
});
