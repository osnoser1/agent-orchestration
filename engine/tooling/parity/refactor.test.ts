import assert from "node:assert/strict";
import test from "node:test";

import { pythonRegex } from "../../src/parity/regex.ts";
import { parseTimestamp } from "./date.ts";

void test("Python regex rewriting preserves escapes and named backreferences", () => {
  assert.equal(pythonRegex(String.raw`\A(?P<x>\w+)\s+(?P=x)\Z`).test("É_ É_"), true);
  assert.equal(pythonRegex(String.raw`[]a]+`).test("]a"), true);
  assert.throws(() => pythonRegex(String.raw`[\W]`), SyntaxError);
  assert.throws(() => pythonRegex(String.raw`(?P=missing`), SyntaxError);
});

void test("timestamp offset validation and microseconds survive extraction", () => {
  assert.equal(parseTimestamp("1970-01-01T00:00:00.1234567+01:30", 0), -5_399_876_544n);
  assert.equal(parseTimestamp("1970-01-01T00:00:00+24:00", 0), null);
  assert.equal(parseTimestamp("1970-01-01T00:00:00+00:60", 0), null);
  assert.throws(() => parseTimestamp("1970-01-01", 1440), RangeError);
});
