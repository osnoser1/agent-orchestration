import assert from "node:assert/strict";
import test from "node:test";

import { comments } from "./added-comments.ts";

void test("escaped template text does not mask a later expression comment", () => {
  assert.deepEqual(comments("const x = `escaped \\` text ${1 /* found */}`;"), ["/* found */"]);
});
