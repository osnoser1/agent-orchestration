import assert from "node:assert/strict";
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";

import { checkLimits, identity, readBaseline } from "./function-limits.ts";

void test("fragments ratchet independently and identify names and positions", (t) => {
  const root = mkdtempSync(join(tmpdir(), "function-limits-"));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const diag = (name: string, line: number, count: number) => ({
    filename: "src/a.ts",
    code: "eslint(complexity)",
    message: `function ${name} has a complexity of ${count}. Maximum allowed is 20.`,
    labels: [{ span: { line, column: 1 } }],
  });
  const items = [diag("`f22`", 1, 22), diag("`f22`", 2, 23), diag("", 3, 24), diag("", 4, 25)];
  assert.equal(new Set(items.map((item) => identity(item).key)).size, 4);
  assert.match(identity(items[0]!).key, /f22/u);
  assert.equal(checkLimits(root, items).length, 4);
  const path = join(root, "tooling/function-limits-baseline/src/a.ts.json");
  mkdirSync(join(root, "tooling/function-limits-baseline/src"), { recursive: true });
  const baseline = Object.fromEntries(
    items.map((item) => [identity(item).key, identity(item).count]),
  );
  writeFileSync(path, JSON.stringify(baseline));
  assert.deepEqual(checkLimits(root, items), []);
  assert.match(checkLimits(root, [diag("`f22`", 1, 23), ...items.slice(1)]).join(), /Split/u);
  assert.match(checkLimits(root, [diag("`f22`", 1, 21), ...items.slice(1)]).join(), /Set.*21/u);
  assert.match(checkLimits(root, items.slice(1)).join(), /Remove stale/u);
  assert.match(checkLimits(root, []).join(), /Remove stale.*a.ts.json/u);
});

void test("conflicts retain the lower bound and deletions", () => {
  const text =
    '{\n<<<<<<< HEAD\n"a": 30, "removed": 40\n||||||| base\n"a": 35, "removed": 40\n=======\n"a": 25\n>>>>>>> branch\n}\n';
  assert.deepEqual(readBaseline(text), { values: { a: 25 }, conflict: true });
  assert.throws(() => readBaseline('{"a": -1}'), /invalid bound/u);
});
