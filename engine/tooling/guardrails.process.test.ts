import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";

import { checkLimits } from "./function-limits.ts";
import { checkJavaScript } from "./js-allowlist.ts";
import { headroom } from "./line-headroom.ts";

void test("JavaScript requires a reasoned exception", (t) => {
  const root = mkdtempSync(join(tmpdir(), "js-allowlist-"));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  writeFileSync(join(root, "new.mjs"), "");
  assert.match(
    checkJavaScript(root, {}).join(),
    /convert to \.ts or add an entry with a reason to tooling\/js-allowlist.ts/u,
  );
  assert.equal(checkJavaScript(root, { "new.mjs": "fixture" }).length, 0);
  assert.equal(checkJavaScript(root, { "new.mjs": " " }).length, 1);
  mkdirSync(join(root, ".hidden"));
  writeFileSync(join(root, ".hidden", "nested.js"), "");
  assert.match(checkJavaScript(root, { "new.mjs": "fixture" }).join(), /\.hidden\/nested.js/u);
});

void test("oxlint diagnostics enforce function limits and modified switch complexity", (t) => {
  const root = mkdtempSync(join(tmpdir(), "function-limits-process-"));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const file = join(root, "fixture.ts");
  const cases = Array.from({ length: 25 }, (_, i) => `case ${i}: return ${i};`).join(" ");
  writeFileSync(
    file,
    `function switchOnly(x) { switch (x) { ${cases} } }\nfunction f22(x) { ${"if (x) x++; ".repeat(21)} }\nfunction long() { ${"foo(); ".repeat(76)} }`,
  );
  const result = spawnSync(
    process.execPath,
    ["node_modules/oxlint/bin/oxlint", "-c", "tooling/function-limits.json", "-f", "json", file],
    { encoding: "utf8" },
  );
  assert.equal(result.status, 0, result.stderr);
  const diagnostics = (
    JSON.parse(result.stdout) as { diagnostics: Parameters<typeof checkLimits>[0] }
  ).diagnostics;
  assert.equal(diagnostics.length, 2);
  assert.equal(diagnostics.filter((item) => /f22/u.test(item.message)).length, 1);
  assert.equal(checkLimits(diagnostics).length, 2);
  assert.match(checkLimits(diagnostics).join(), /Split the function/u);
  const cliRoot = mkdtempSync(join(process.cwd(), "limit-fixture-"));
  t.after(() => rmSync(cliRoot, { recursive: true, force: true }));
  writeFileSync(join(cliRoot, "fixture.ts"), `function tooLong() { ${"foo(); ".repeat(76)} }`);
  const cli = spawnSync(process.execPath, ["tooling/function-limits.ts"], { encoding: "utf8" });
  assert.equal(cli.status, 1, cli.stderr);
  assert.match(cli.stderr, /fixture\.ts.*Split the function/u);
});

void test("headroom warns only above ninety percent", (t) => {
  const root = mkdtempSync(join(tmpdir(), "headroom-"));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const engine = join(root, "engine");
  mkdirSync(engine);
  const file = join(engine, "large.ts");
  writeFileSync(file, "x\n".repeat(360));
  assert.deepEqual(headroom(root, ["engine/large.ts"]), []);
  writeFileSync(file, "x\n".repeat(361));
  assert.match(
    headroom(root, ["engine/large.ts"])[0] ?? "",
    /engine\/large.ts: 361 lines, limit 400; action: split/u,
  );
  assert.deepEqual(headroom(root, []), []);
});

void test("regex plugin detects literals and constructors", (t) => {
  const dir = mkdtempSync(join(process.cwd(), "src/regex-fixture-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const file = join(dir, "fixture.ts");
  writeFileSync(file, "export const a = /x/; export const b = new RegExp('x');\n");
  const result = spawnSync(
    process.execPath,
    ["node_modules/oxlint/bin/oxlint", "-f", "json", file],
    { encoding: "utf8" },
  );
  assert.equal(result.status, 1, result.stderr);
  const diagnostics = (JSON.parse(result.stdout) as { diagnostics: Array<{ code: string }> })
    .diagnostics;
  assert.equal(diagnostics.filter((item) => item.code === "parity(no-raw-regex)").length, 2);
  writeFileSync(file, "export const a = 'x'; export const b = 'x';\n");
  const clean = spawnSync(
    process.execPath,
    ["node_modules/oxlint/bin/oxlint", "-f", "json", file],
    { encoding: "utf8" },
  );
  assert.equal(clean.status, 0, clean.stderr);
});
