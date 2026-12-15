import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { dirname, join, relative } from "node:path";
import type { TestContext } from "node:test";
import { fileURLToPath } from "node:url";

type Fixture = { files: Record<string, string>; reportedIn?: string };
type RuleCases = Record<string, { valid: Fixture[]; invalid: Fixture[] }>;
type Diagnostic = { filename: string; code: string };

const engine = fileURLToPath(new URL("../", import.meta.url));

function lint(paths: string[], status: number, config: string): Map<string, string[]> {
  const result = spawnSync(
    process.execPath,
    ["node_modules/oxlint/bin/oxlint", "-c", config, "--deny-warnings", "-f", "json", ...paths],
    { cwd: engine, encoding: "utf8" },
  );
  if (result.error) throw result.error;
  assert.equal(result.status, status, result.stdout + result.stderr);
  const { diagnostics } = JSON.parse(result.stdout) as { diagnostics: Diagnostic[] };
  const byFile = new Map<string, string[]>();
  for (const { filename, code } of diagnostics) {
    const codes = byFile.get(filename) ?? [];
    codes.push(code);
    byFile.set(filename, codes);
  }
  return byFile;
}

export function expectRuleCases(t: TestContext, rules: RuleCases, config = ".oxlintrc.json"): void {
  const root = mkdtempSync(join(engine, "src", "rule-probe-"));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const writeFixture = ({ files, reportedIn }: Fixture, dir: string) => {
    const paths = Object.entries(files).map(([name, source]) => {
      const file = join(dir, name);
      mkdirSync(dirname(file), { recursive: true });
      writeFileSync(file, source);
      return relative(engine, file);
    });
    return {
      paths,
      target: relative(engine, join(dir, reportedIn ?? Object.keys(files)[0] ?? "")),
    };
  };
  const valid: string[] = [];
  const invalid: string[] = [];
  const expected: { code: string; file: string }[] = [];
  for (const [rule, cases] of Object.entries(rules)) {
    assert.ok(cases.valid.length && cases.invalid.length, rule);
    const [plugin, name] = rule.split("/");
    const code = `${plugin}(${name})`;
    for (const [n, fixture] of cases.valid.entries())
      valid.push(...writeFixture(fixture, join(root, `valid-${name}-${n}`)).paths);
    for (const [n, fixture] of cases.invalid.entries()) {
      const { paths, target } = writeFixture(fixture, join(root, `invalid-${name}-${n}`));
      invalid.push(...paths);
      expected.push({ code, file: target });
    }
  }
  assert.equal(lint(valid, 0, config).size, 0);
  const findings = lint(invalid, 1, config);
  for (const { code, file } of expected) {
    const codes = findings.get(file) ?? [];
    assert.ok(codes.includes(code), `${file}: expected ${code}; got ${codes.join(", ")}`);
  }
}
