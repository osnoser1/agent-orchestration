import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";

const engine = join(import.meta.dirname, "..");
const guard = join(engine, "tooling/oxlint-config-guard.ts");
const ratchet = join(engine, "node_modules/@swarm-ax/swarmready/dist/config-ratchet/cli.js");
const retained = [
  "eslint/eqeqeq",
  "eslint/no-shadow",
  "eslint/no-warning-comments",
  "eslint/require-unicode-regexp",
  "import/no-commonjs",
  "import/no-cycle",
  "import/no-duplicates",
  "import/no-mutable-exports",
  "typescript/await-thenable",
  "typescript/ban-ts-comment",
  "typescript/consistent-type-exports",
  "typescript/no-deprecated",
  "typescript/no-import-type-side-effects",
  "typescript/no-misused-promises",
  "typescript/no-unnecessary-type-assertion",
  "typescript/only-throw-error",
  "typescript/prefer-promise-reject-errors",
  "typescript/require-await",
  "typescript/switch-exhaustiveness-check",
  "unicorn/prefer-node-protocol",
  "unicorn/prefer-string-replace-all",
];
type Config = {
  options: { typeAware: boolean; typeCheck: boolean };
  rules: Record<string, unknown> & {
    "swarmready/no-policy-suppression": [string, { rules: string[] }];
  };
  overrides: { files: string[]; rules: Record<string, string> }[];
};

function git(root: string, ...args: string[]): string {
  const result = spawnSync("git", ["-C", root, ...args], { encoding: "utf8" });
  assert.equal(result.status, 0, result.stderr);
  return result.stdout.trim();
}
function commit(root: string): void {
  git(root, "add", ".");
  git(
    root,
    "-c",
    "user.name=Test",
    "-c",
    "user.email=test@example.invalid",
    "commit",
    "-qm",
    "fixture",
  );
}
function run(root: string, script: string, ...args: string[]) {
  return spawnSync(process.execPath, [script, ...args], {
    cwd: join(root, "engine"),
    encoding: "utf8",
  });
}
function fixture(t: import("node:test").TestContext): { root: string; config: Config } {
  const root = mkdtempSync(join(tmpdir(), "ao-oxlint-guard-"));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  mkdirSync(join(root, "engine"));
  git(root, "init", "-q");
  const config = JSON.parse(readFileSync(join(engine, ".oxlintrc.json"), "utf8")) as Config;
  writeFileSync(join(root, "engine/.oxlintrc.json"), JSON.stringify(config));
  commit(root);
  return { root, config };
}

void test("ratchet rejects root and override weakening for every retained rule", (t) => {
  const { root, config } = fixture(t);
  const preset = JSON.parse(
    readFileSync(join(engine, "node_modules/@swarm-ax/swarmready/presets/node-cli.json"), "utf8"),
  ) as { rules: Record<string, unknown> };
  for (const rule of Object.keys(preset.rules)) {
    if (rule !== "swarmready/no-policy-suppression")
      assert.ok(config.rules["swarmready/no-policy-suppression"][1].rules.includes(rule), rule);
  }
  for (const rule of retained)
    assert.ok(config.rules["swarmready/no-policy-suppression"][1].rules.includes(rule), rule);
  const base = git(root, "rev-parse", "HEAD");
  for (const rule of retained) delete config.rules[rule];
  writeFileSync(join(root, "engine/.oxlintrc.json"), JSON.stringify(config));
  commit(root);
  let result = run(root, ratchet, "--base", base, "--config", "engine/.oxlintrc.json");
  assert.equal(result.status, 1, result.stderr);
  for (const rule of retained) assert.ok(result.stderr.includes(`rules["${rule}"]`), rule);
  git(root, "reset", "--hard", "-q", base);
  const next = JSON.parse(readFileSync(join(root, "engine/.oxlintrc.json"), "utf8")) as Config;
  next.overrides.push({
    files: ["src/**/*.ts"],
    rules: Object.fromEntries(retained.map((rule) => [rule, "off"])),
  });
  writeFileSync(join(root, "engine/.oxlintrc.json"), JSON.stringify(next));
  commit(root);
  result = run(root, ratchet, "--base", base, "--config", "engine/.oxlintrc.json");
  assert.equal(result.status, 1, result.stderr);
  for (const rule of retained) assert.ok(result.stderr.includes(`overrides sets "${rule}"`), rule);
});

void test("guard rejects disabled type options and unapproved nested configs", (t) => {
  const { root, config } = fixture(t);
  const path = join(root, "engine/.oxlintrc.json");
  assert.equal(run(root, guard).status, 0);
  for (const key of ["typeAware", "typeCheck"] as const) {
    config.options[key] = false;
    writeFileSync(path, JSON.stringify(config));
    const result = run(root, guard);
    assert.equal(result.status, 1);
    assert.ok(result.stderr.includes(`options.${key}`));
    config.options[key] = true;
  }
  writeFileSync(path, JSON.stringify(config));
  const nested = "engine/src/nested/.oxlintrc.json";
  const content = '{"rules":{"import/no-cycle":"off"}}';
  mkdirSync(join(root, "engine/src/nested"), { recursive: true });
  writeFileSync(join(root, nested), content);
  let result = run(root, guard);
  assert.equal(result.status, 1);
  assert.ok(result.stderr.includes(nested));
  const dir = join(root, ".swarmready/oxlint-nested");
  mkdirSync(dir, { recursive: true });
  const fragment = {
    path: nested,
    sha256: createHash("sha256").update(content).digest("hex"),
    reason: "fixture",
  };
  writeFileSync(join(dir, "fixture.json"), JSON.stringify(fragment));
  assert.equal(run(root, guard).status, 0);
  writeFileSync(join(root, nested), "{}");
  result = run(root, guard);
  assert.equal(result.status, 1);
  assert.ok(result.stderr.includes(nested));
});
