import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtempSync, mkdirSync, writeFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";

import { addedComments, check } from "./added-comments.ts";

void test("reports new comment occurrences after normalizing whitespace", () => {
  assert.deepEqual(addedComments("// old comment\n", "// old   comment\n// new\n// new\n"), [
    "// new",
    "// new",
  ]);
});

void test("skips literals and preserves comments in template expressions", () => {
  const source =
    'const a = "// string"; const b = /https?:\\/\\/example/; const c = `// text ${1 /* actual */}`;';
  assert.deepEqual(addedComments("", source), ["/* actual */"]);
});

void test("recognizes a regex after a control condition", () => {
  assert.deepEqual(addedComments("", "if (ready) /[/*]/.test(value); // actual\n"), ["// actual"]);
});

void test("exempts directives and license headers", () => {
  assert.deepEqual(
    addedComments(
      "",
      "#!/usr/bin/env node\n// SPDX-License-Identifier: MIT\n// eslint-disable-next-line no-console\n/* c8 ignore next */\n",
    ),
    [],
  );
});

void test("exempts multiline license blocks", () => {
  assert.deepEqual(
    addedComments("", "/*!\n * Copyright Example\n * Licensed under MIT\n */\n"),
    [],
  );
});

void test("repository comparison honors only valid path authorizations", (t) => {
  const root = mkdtempSync(join(tmpdir(), "added-comments-"));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const git = (...args: string[]) => execFileSync("git", args, { cwd: root, stdio: "ignore" });
  git("init", "-q");
  git("config", "user.email", "test@example.invalid");
  git("config", "user.name", "Test");
  mkdirSync(join(root, "engine"));
  writeFileSync(join(root, "engine/a.ts"), "// old\n");
  git("add", "engine/a.ts");
  git("commit", "-qm", "base");
  writeFileSync(join(root, "engine/a.ts"), "// old\n// new\n");
  assert.match(check(root, "HEAD").join(""), /1 new comment/u);
  mkdirSync(join(root, "tools/added-comments/engine"), { recursive: true });
  const fragment = join(root, "tools/added-comments/engine/a.ts.json");
  writeFileSync(fragment, JSON.stringify({ path: "engine/a.ts", request: "#123" }));
  assert.deepEqual(check(root, "HEAD"), []);
  writeFileSync(fragment, JSON.stringify({ path: "engine/a.ts", request: "" }));
  assert.match(check(root, "HEAD").join(""), /1 new comment/u);
  git("reset", "--hard", "-q", "HEAD");
  git("mv", "engine/a.ts", "engine/renamed.ts");
  assert.deepEqual(check(root, "HEAD"), []);
});
