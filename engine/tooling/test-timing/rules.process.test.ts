import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { join, relative } from "node:path";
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

void test("timing rules warn on violating fixtures and leave the command successful", (t) => {
  const dir = mkdtempSync(join(engine, "timing-fixtures-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const files = Object.entries(cases).map(([rule, source]) => {
    const file = join(dir, `${rule}.test.ts`);
    writeFileSync(file, `import test from 'node:test';\n${source}\n`);
    return file;
  });
  const result = spawnSync(
    process.execPath,
    [oxlint, "-c", "tooling/test-timing/oxlint.json", "-f", "json", ...files],
    { cwd: engine, encoding: "utf8" },
  );
  assert.equal(result.status, 0, result.stderr);
  const diagnostics = JSON.parse(result.stdout).diagnostics as Array<{
    code: string;
    filename: string;
  }>;
  for (const rule of Object.keys(cases)) {
    assert.ok(
      diagnostics.some(
        (item) => item.code === `test-timing(${rule})` && item.filename.endsWith(`${rule}.test.ts`),
      ),
      rule,
    );
  }
});

void test("aliased node:test calls and test context methods are detected", (t) => {
  const dir = mkdtempSync(join(engine, "timing-aliases-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const file = join(dir, "aliases.test.ts");
  writeFileSync(
    file,
    `import { test as check } from 'node:test';\ncheck('a', { timeout: 10 }, (ctx) => { ctx.skip(); });\n`,
  );
  const result = spawnSync(
    process.execPath,
    [oxlint, "-c", "tooling/test-timing/oxlint.json", "-f", "json", file],
    {
      cwd: engine,
      encoding: "utf8",
    },
  );
  assert.equal(result.status, 0, result.stderr);
  const diagnostics = JSON.parse(result.stdout).diagnostics as Array<{ code: string }>;
  for (const rule of ["no-short-runtime-timeouts", "no-skipped-node-tests"]) {
    assert.ok(
      diagnostics.some((item) => item.code === `test-timing(${rule})`),
      rule,
    );
  }
});

void test("safe and process-lane fixtures do not trigger timing rules", (t) => {
  const dir = mkdtempSync(join(engine, "timing-safe-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const unit = join(dir, "safe.test.ts");
  const processFile = join(dir, "safe.process.test.ts");
  writeFileSync(
    unit,
    `import test from 'node:test';\ntest('ok', { timeout: 5000, skip: false }, () => { server.listen(0); });\n`,
  );
  writeFileSync(
    processFile,
    `import { spawn } from 'node:child_process';\nsetTimeout(() => {}, 10);\nserver.listen(3000);\n`,
  );
  const result = spawnSync(
    process.execPath,
    [oxlint, "-c", "tooling/test-timing/oxlint.json", "-f", "json", unit, processFile],
    { cwd: engine, encoding: "utf8" },
  );
  assert.equal(result.status, 0, result.stderr);
  assert.deepEqual(JSON.parse(result.stdout).diagnostics, []);
});

void test("timer and filesystem import aliases are checked", (t) => {
  const dir = mkdtempSync(join(engine, "timing-imports-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const file = join(dir, "aliases.test.ts");
  writeFileSync(
    file,
    `import { setTimeout as delay } from 'node:timers/promises';\nimport { existsSync as exists } from 'node:fs';\nimport { strictEqual as eq } from 'node:assert';\ndelay(1000); while (exists('x')) {} eq(Date.now(), 0);\n`,
  );
  const result = spawnSync(
    process.execPath,
    [oxlint, "-c", "tooling/test-timing/oxlint.json", "-f", "json", file],
    {
      cwd: engine,
      encoding: "utf8",
    },
  );
  assert.equal(result.status, 0, result.stderr);
  const codes = (JSON.parse(result.stdout).diagnostics as Array<{ code: string }>).map(
    (item) => item.code,
  );
  for (const rule of [
    "no-real-time-sleeps",
    "no-long-fixed-sleeps",
    "no-file-handoff-by-existence",
    "no-wall-clock-assertions",
  ])
    assert.ok(codes.includes(`test-timing(${rule})`), rule);
});

void test("exemptions suppress only matching findings and warn when invalid or stale", (t) => {
  const dir = mkdtempSync(join(engine, "timing-exempt-"));
  const root = join(engine, "tooling/test-timing/exemptions");
  mkdirSync(root, { recursive: true });
  const fragments = mkdtempSync(join(root, "test-"));
  t.after(() => {
    rmSync(dir, { recursive: true, force: true });
    rmSync(fragments, { recursive: true, force: true });
  });
  const file = join(dir, "probe.test.ts");
  writeFileSync(file, "setTimeout(() => {}, 10);\n");
  const fragment = join(fragments, "probe.json");
  const run = () =>
    spawnSync(process.execPath, ["tooling/test-timing/lint.mjs"], {
      cwd: engine,
      encoding: "utf8",
    });
  const finding = run();
  assert.equal(finding.status, 0, finding.stderr);
  assert.match(finding.stderr, /no-real-time-sleeps/u);
  writeFileSync(
    fragment,
    JSON.stringify({
      path: relative(engine, file),
      rule: "no-real-time-sleeps",
      line: 1,
      request: "EX-1",
    }),
  );
  const exempt = run();
  assert.equal(exempt.status, 0, exempt.stderr);
  assert.doesNotMatch(exempt.stderr, /no-real-time-sleeps/u);
  writeFileSync(
    fragment,
    JSON.stringify({
      path: relative(engine, file),
      rule: "no-real-time-sleeps",
      line: 2,
      request: "EX-1",
    }),
  );
  assert.match(run().stderr, /Remove stale exemption/u);
  writeFileSync(fragment, "{}");
  assert.match(run().stderr, /Fix or remove invalid exemption/u);
});

void test("node:test skip, todo and focus variants warn while explicit false is safe", (t) => {
  const dir = mkdtempSync(join(engine, "timing-node-test-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const file = join(dir, "variants.test.ts");
  writeFileSync(
    file,
    `import { test, it, describe } from 'node:test';
test.skip('a', () => {});
test.todo('b');
it.only('c', () => {});
describe.only('d', () => {});
test('e', { skip: true }, () => {});
test('f', { todo: true }, () => {});
test('g', { only: true }, () => {});
test('h', ctx => ctx.skip());
test('i', ctx => ctx.todo());
test('j', { skip: false, todo: false, only: false }, () => {});
`,
  );
  const result = spawnSync(
    process.execPath,
    [oxlint, "-c", "tooling/test-timing/oxlint.json", "-f", "json", file],
    {
      cwd: engine,
      encoding: "utf8",
    },
  );
  assert.equal(result.status, 0, result.stderr);
  const diagnostics = JSON.parse(result.stdout).diagnostics as Array<{ code: string }>;
  assert.equal(
    diagnostics.filter((item) => item.code === "test-timing(no-skipped-node-tests)").length,
    9,
  );
});

void test("behaviour scenario accepts an ephemeral port and warns on its regression", (t) => {
  const scenario = JSON.parse(
    readFileSync(
      new URL("../../../tests/fixtures/behaviour/test-timing.json", import.meta.url),
      "utf8",
    ),
  ) as {
    replay: Array<{ call: { source: string } }>;
    regression: { insert: { source: string } };
  };
  const dir = mkdtempSync(join(engine, "timing-behaviour-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const file = join(dir, "port.test.ts");
  const diagnostics = (source: string) => {
    writeFileSync(file, source);
    const result = spawnSync(
      oxlint,
      ["-c", "tooling/test-timing/oxlint.json", "-f", "json", file],
      { cwd: engine, encoding: "utf8" },
    );
    assert.equal(result.status, 0, result.stderr);
    return (JSON.parse(result.stdout).diagnostics as Array<{ code: string }>).map(
      (item) => item.code,
    );
  };
  assert.deepEqual(diagnostics(scenario.replay[0]!.call.source), []);
  assert.ok(
    diagnostics(scenario.regression.insert.source).includes("test-timing(no-fixed-listen-ports)"),
  );
});
