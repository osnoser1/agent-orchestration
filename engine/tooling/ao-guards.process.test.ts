import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

import { expectRuleCases } from "./expect-rule-cases.ts";

const leaf = "export const value = 'a';\n";

const lock = "const fd = openSync('fixture.lock', 'wx');\n";

const engineCases = {
  "swarmready/no-internal-barrels": {
    valid: [{ files: { "index.ts": leaf } }],
    invalid: [
      {
        files: { "index.ts": "export * from './leaf.ts';\n", "leaf.ts": leaf },
        reportedIn: "index.ts",
      },
      {
        files: {
          "index.ts": "import { value } from './leaf.ts';\nexport { value };\n",
          "leaf.ts": leaf,
        },
        reportedIn: "index.ts",
      },
    ],
  },
  "eslint/require-unicode-regexp": {
    valid: [{ files: { "leaf.ts": leaf } }],
    invalid: [{ files: { "leaf.ts": "void /a/;\n" } }],
  },
  "import/no-cycle": {
    valid: [{ files: { "leaf.ts": leaf, "consumer.ts": "import './leaf.ts';\n" } }],
    invalid: [
      {
        files: { "a.ts": "import './b.ts';\n", "b.ts": "import './a.ts';\n" },
        reportedIn: "a.ts",
      },
    ],
  },
  "parity/no-raw-regex": {
    valid: [
      {
        files: {
          "leaf.ts":
            "import { pythonRegex } from '../../parity/regex.ts';\nvoid pythonRegex('a');\n",
        },
      },
    ],
    invalid: [{ files: { "leaf.ts": "void /a/u;\n" } }],
  },
  "swarmready/descriptor-lock-identity": {
    valid: [
      {
        files: {
          "leaf.ts":
            "import { closeSync, fstatSync, openSync } from 'node:fs';\n" +
            lock +
            "const identity = fstatSync(fd).ino;\ncloseSync(fd);\nexport { identity };\n",
        },
      },
    ],
    invalid: [
      {
        files: {
          "leaf.ts":
            "import { closeSync, openSync, statSync } from 'node:fs';\n" +
            lock +
            "const identity = statSync('fixture.lock').ino;\ncloseSync(fd);\nexport { identity };\n",
        },
      },
    ],
  },
  "swarmready/no-direct-process-group-signals": {
    valid: [{ files: { "leaf.ts": "process.kill(1, 'SIGTERM');\n" } }],
    invalid: [{ files: { "leaf.ts": "process.kill(-1, 'SIGTERM');\n" } }],
  },
};

function timingCase(valid: string, invalid: string) {
  const file = (source: string) => ({ files: { "leaf.test.ts": source } });
  return { valid: [file(valid)], invalid: [file(invalid)] };
}

const timingCases = {
  "test-timing/no-file-handoff-by-existence": timingCase(
    "if (existsSync('fixture')) consume();",
    "while (existsSync('fixture')) {}",
  ),
  "test-timing/no-fixed-listen-ports": timingCase("server.listen(0);", "server.listen(3000);"),
  "test-timing/no-long-fixed-sleeps": timingCase(
    "queueMicrotask(callback);",
    "setTimeout(callback, 1000);",
  ),
  "test-timing/no-real-time-sleeps": timingCase(
    "queueMicrotask(callback);",
    "setTimeout(callback, 10);",
  ),
  "test-timing/no-short-runtime-timeouts": timingCase(
    "import test from 'node:test';\ntest('fixture', { timeout: 5000 }, () => {});",
    "import test from 'node:test';\ntest('fixture', { timeout: 1000 }, () => {});",
  ),
  "test-timing/no-skipped-node-tests": timingCase(
    "import test from 'node:test';\ntest('fixture', () => {});",
    "import test from 'node:test';\ntest.skip('fixture', () => {});",
  ),
  "test-timing/no-unit-child-processes": timingCase(
    "import { existsSync } from 'node:fs';",
    "import { spawn } from 'node:child_process';",
  ),
  "test-timing/no-wall-clock-assertions": timingCase(
    "assert.equal(elapsed, 0);",
    "assert.equal(Date.now(), 0);",
  ),
};

function protectedRules(): string[] {
  const config = JSON.parse(
    readFileSync(new URL("../.oxlintrc.json", import.meta.url), "utf8"),
  ) as {
    rules: { "swarmready/no-policy-suppression": [string, { rules: string[] }] };
  };
  return config.rules["swarmready/no-policy-suppression"][1].rules;
}

void test("engine lint policy covers new source files", (t) => {
  const rules = protectedRules();
  assert.deepEqual(
    rules.toSorted(),
    [...Object.keys(engineCases), ...Object.keys(timingCases)].sort(),
    "protected rules must match the rules with passing and failing examples",
  );
  expectRuleCases(t, {
    ...engineCases,
    "swarmready/no-policy-suppression": {
      valid: [
        { files: { "leaf.ts": "// oxlint-disable-next-line no-debugger -- fixture\ndebugger;\n" } },
      ],
      invalid: [
        ...rules.map((rule) => ({
          files: { "leaf.ts": `// oxlint-disable-next-line ${rule} -- fixture\n${leaf}` },
        })),
        {
          files: {
            "leaf.ts":
              "// oxlint-disable-next-line parity/no-raw-regex -- fixture\nconsole.log(/a/u.test('a'));\n",
          },
        },
        { files: { "leaf.ts": "/* oxlint-disable */\n" } },
        { files: { "leaf.ts": "/* eslint-disable */\n" } },
        { files: { "leaf.ts": "/* eslint-disable-line\n test-timing/no-skipped-node-tests */\n" } },
        {
          files: { "leaf.ts": "// eslint-disable-next-line swarmready/descriptor-lock-identity\n" },
        },
        { files: { "leaf.ts": "// oxlint-disable-next-line swarmready/no-policy-suppression\n" } },
        { files: { "leaf.ts": "/* oxlint-disable import/no-cycle */\n" } },
      ],
    },
  });
});

void test("engine timing policy covers new unit tests", (t) => {
  expectRuleCases(t, timingCases, "tooling/test-timing/oxlint.json");
});
