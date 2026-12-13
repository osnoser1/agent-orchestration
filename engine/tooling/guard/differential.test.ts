import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import test from "node:test";

import fc from "fast-check";

import { guard } from "./command.ts";
import { commands } from "./shell.ts";

void test("guard and shell parsing match the pre-refactor corpus", () => {
  // The digest was recorded from 1b947873ff43f97e44c4f975fbd96c1cc7df91ff.
  const fragments = [
    "pkill",
    "kill",
    "pgrep",
    "gh",
    "api",
    "while",
    "for",
    "do",
    "done",
    "sleep 5",
    "x=$(pgrep node)",
    "$(kill 1)",
    "sh -c",
    "watch",
    "export AO_GITHUB_POLL=user-requested",
    "unset AO_GITHUB_POLL",
    "'quoted'",
    '"quoted"',
    "# comment\n",
    "<<EOF\n$(pkill x)\nEOF\n",
    " ",
    ";",
    "|",
    "&&",
    "\n",
    "\\",
    "(",
    ")",
    ">",
    "2>&1",
    "x",
    "0",
    "1",
  ];
  const inputs = fc.sample(fc.array(fc.constantFrom(...fragments), { maxLength: 30 }), {
    seed: 736,
    numRuns: 2000,
  });
  const hash = createHash("sha256");
  for (const parts of inputs) {
    const input = parts.join("");
    hash.update(JSON.stringify([input, [...commands(input)], guard(input), guard(input, true)]));
    hash.update("\n");
  }
  assert.equal(
    hash.digest("hex"),
    "908bd704766d6832c9a8bbc31b3dda5ff3228320f795e1d1221d68c8f80dc71a",
  );
});
