import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { basename, join, relative } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const engine = fileURLToPath(new URL("../../", import.meta.url));
const oxlint = join(engine, "node_modules/oxlint/bin/oxlint");
const cases: Record<string, string> = {
  "no-real-time-sleeps": "setTimeout(() => {}, 10);",
  "no-wall-clock-assertions": "assert.equal(Date.now(), 0);",
  "no-file-handoff-by-existence": "while (existsSync('x')) {}",
  "no-fixed-listen-ports": "server.listen(3000);",
  "no-unit-child-processes": "import { spawn } from 'node:child_process';",
  "no-short-runtime-timeouts": "test('x', {timeout: 1000}, () => {});",
  "no-long-fixed-sleeps": "setTimeout(() => {}, 1000);",
  "no-skipped-node-tests": "test.skip('x', () => {});",
};

void test("timing rules, aliases and the behaviour scenario", (t) => {
  const dir = mkdtempSync(join(engine, "timing-fixtures-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const files: string[] = [];
  const add = (name: string, source: string) => {
    const path = join(dir, name);
    writeFileSync(path, source);
    files.push(path);
  };
  for (const [rule, source] of Object.entries(cases))
    add(`${rule}.test.ts`, `import test from 'node:test';\n${source}\n`);
  add(
    "node-alias.test.ts",
    `import { test as check } from 'node:test';\ncheck('a', { timeout: 10 }, ctx => { ctx.skip(); });\n`,
  );
  add(
    "safe.test.ts",
    `import test from 'node:test';\ntest('ok', {timeout: 5000, skip: false}, () => { server.listen(0); });\n`,
  );
  add(
    "safe.process.test.ts",
    `import { spawn } from 'node:child_process';\nsetTimeout(() => {}, 10); server.listen(3000);\n`,
  );
  add(
    "imports.test.ts",
    `import { setTimeout as delay } from 'node:timers/promises';\nimport { existsSync as exists } from 'node:fs';\nimport { strictEqual as eq } from 'node:assert';\ndelay(1000); while (exists('x')) {} eq(Date.now(), 0);\n`,
  );
  add(
    "variants.test.ts",
    `import { test, it, describe } from 'node:test';
test.skip('a', () => {}); test.todo('b'); it.only('c', () => {}); describe.only('d', () => {});
test('e', {skip: true}, () => {}); test('f', {todo: true}, () => {}); test('g', {only: true}, () => {});
test('h', ctx => ctx.skip()); test('i', ctx => ctx.todo());
test('j', {skip: false, todo: false, only: false}, () => {});
`,
  );
  const scenario = JSON.parse(
    readFileSync(
      new URL("../../../tests/fixtures/behaviour/test-timing.json", import.meta.url),
      "utf8",
    ),
  ) as {
    replay: Array<{ call: { source: string } }>;
    regression: { insert: { source: string } };
  };
  assert.ok(scenario.replay[0]);
  add("behaviour-safe.test.ts", scenario.replay[0].call.source);
  add("behaviour-regression.test.ts", scenario.regression.insert.source);
  const result = spawnSync(
    process.execPath,
    [oxlint, "-c", "tooling/test-timing/oxlint.json", "-f", "json", ...files],
    { cwd: engine, encoding: "utf8" },
  );
  assert.equal(result.status, 0, result.stderr);
  const diagnostics = (
    JSON.parse(result.stdout) as {
      diagnostics: Array<{
        code: string;
        filename: string;
      }>;
    }
  ).diagnostics;
  checkDiagnostics(diagnostics);
});

function checkDiagnostics(diagnostics: Array<{ code: string; filename: string }>) {
  const codes = (file: string) =>
    diagnostics.filter((item) => basename(item.filename) === file).map((item) => item.code);
  const contains = (file: string, rule: string) =>
    assert.ok(codes(file).includes(`test-timing(${rule})`), `${file}: ${rule}`);
  for (const rule of Object.keys(cases)) contains(`${rule}.test.ts`, rule);
  for (const rule of ["no-short-runtime-timeouts", "no-skipped-node-tests"])
    contains("node-alias.test.ts", rule);
  for (const rule of [
    "no-real-time-sleeps",
    "no-long-fixed-sleeps",
    "no-file-handoff-by-existence",
    "no-wall-clock-assertions",
  ])
    contains("imports.test.ts", rule);
  for (const file of ["safe.test.ts", "safe.process.test.ts", "behaviour-safe.test.ts"])
    assert.deepEqual(codes(file), [], file);
  assert.equal(
    codes("variants.test.ts").filter((code) => code === "test-timing(no-skipped-node-tests)")
      .length,
    9,
  );
  contains("behaviour-regression.test.ts", "no-fixed-listen-ports");
}

void test("exemptions suppress only matching findings and warn when invalid or stale", (t) => {
  const dir = mkdtempSync(join(engine, "timing-exempt-"));
  const root = join(engine, "tooling/test-timing/exemptions");
  mkdirSync(root, { recursive: true });
  const fragments = mkdtempSync(join(root, "test-"));
  t.after(() => {
    rmSync(dir, { recursive: true, force: true });
    rmSync(fragments, { recursive: true, force: true });
  });
  const exempt = join(dir, "exempt.test.ts");
  const unmatched = join(dir, "unmatched.test.ts");
  writeFileSync(exempt, "setTimeout(() => {}, 10);\n");
  writeFileSync(unmatched, "setTimeout(() => {}, 10);\n");
  const item = {
    path: relative(engine, exempt),
    rule: "no-real-time-sleeps",
    line: 1,
    request: "EX-1",
  };
  writeFileSync(join(fragments, "valid.json"), JSON.stringify(item));
  writeFileSync(join(fragments, "stale.json"), JSON.stringify({ ...item, line: 2 }));
  writeFileSync(join(fragments, "invalid.json"), "{}");
  const result = spawnSync(process.execPath, ["tooling/test-timing/lint.ts"], {
    cwd: engine,
    encoding: "utf8",
  });
  assert.equal(result.status, 0, result.stderr);
  assert.match(result.stderr, /unmatched\.test\.ts:1: test-timing\(no-real-time-sleeps\)/u);
  assert.doesNotMatch(result.stderr, /exempt\.test\.ts:1/u);
  assert.match(result.stderr, /Remove stale exemption/u);
  assert.match(result.stderr, /Fix or remove invalid exemption/u);
});
