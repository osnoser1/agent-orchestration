import test from "node:test";

import { expectRuleCases } from "./expect-rule-cases.ts";

const leaf = "export const value = 'a';\n";

void test("engine lint policy covers new source files", (t) => {
  expectRuleCases(t, {
    "swarmready(no-policy-suppression)": {
      valid: [
        { files: { "leaf.ts": "// oxlint-disable-next-line no-debugger -- fixture\ndebugger;\n" } },
      ],
      invalid: [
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
    "swarmready(no-internal-barrels)": {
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
    "eslint(require-unicode-regexp)": {
      valid: [{ files: { "leaf.ts": leaf } }],
      invalid: [{ files: { "leaf.ts": "void /a/;\n" } }],
    },
    "import(no-cycle)": {
      valid: [{ files: { "leaf.ts": leaf, "consumer.ts": "import './leaf.ts';\n" } }],
      invalid: [
        {
          files: { "a.ts": "import './b.ts';\n", "b.ts": "import './a.ts';\n" },
          reportedIn: "a.ts",
        },
      ],
    },
    "parity(no-raw-regex)": {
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
  });
});
