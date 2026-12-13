import assert from "node:assert/strict";
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync, existsSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";

import { checkSizes } from "./max-lines.ts";

await test("new files warn, legacy fragments only shrink or disappear", (t) => {
  const root = mkdtempSync(join(tmpdir(), "sizes-"));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const file = join(root, "new.ts");
  const baseline = join(root, "tooling/max-lines-baseline");
  mkdirSync(baseline, { recursive: true });
  const fragment = join(baseline, "new.ts.max-lines");
  writeFileSync(file, "a\n".repeat(401));
  writeFileSync(join(root, "new.test.ts"), "a\n".repeat(600));
  assert.deepEqual(checkSizes(root, true), [
    "Split engine/new.ts (401 lines) to at most 400 lines.",
  ]);
  assert.equal(existsSync(fragment), false);
  writeFileSync(fragment, "410\n");
  assert.match(checkSizes(root).join(""), /Set/u);
  assert.deepEqual(checkSizes(root, true), []);
  assert.equal(readFileSync(fragment, "utf8"), "401\n");
  writeFileSync(file, "a\n".repeat(402));
  assert.match(checkSizes(root, true).join(""), /401 lines/u);
  writeFileSync(fragment, "<<<<<<< HEAD\n405\n=======\n401\n>>>>>>> other\n");
  assert.match(checkSizes(root, true).join(""), /401 lines/u);
  assert.equal(readFileSync(fragment, "utf8"), "401\n");
  writeFileSync(file, "");
  assert.deepEqual(checkSizes(root, true), []);
  assert.equal(existsSync(fragment), false);
});
