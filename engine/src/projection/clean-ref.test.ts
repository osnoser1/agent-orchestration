import assert from "node:assert/strict";
import { test } from "node:test";

import { cleanRef } from "./clean-ref.ts";

void test("legacy keys retain Python whitespace, path and punctuation rules", () => {
  assert.equal(cleanRef(" \u001c\u0085"), null);
  assert.equal(cleanRef("\u001c./dir/name! /"), "name");
  assert.equal(cleanRef("C:\\dir\\name"), "C:-dir-name");
  assert.equal(cleanRef("~repo/!!!"), "item");
  assert.equal(cleanRef("a".repeat(63) + " ! b"), "a".repeat(63) + "-");
  assert.equal(cleanRef("a:#._---b"), "a:#._---b");
  assert.equal(cleanRef("--a--b--"), "a--b");
  assert.equal(cleanRef("PR #123 - fix"), "PR-#123---fix");
  assert.equal(cleanRef("a".repeat(62) + "--b"), "a".repeat(62) + "--");
  assert.equal(cleanRef("a".repeat(62) + "---"), "a".repeat(62));
});
