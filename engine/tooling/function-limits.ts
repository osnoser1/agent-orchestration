import { spawnSync } from "node:child_process";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

type Diagnostic = { filename: string; code: string; message: string };
type Baseline = Record<string, number>;

export function checkLimits(diagnostics: Diagnostic[], baseline: Baseline): string[] {
  const seen = new Set<string>();
  const errors: string[] = [];
  for (const diagnostic of diagnostics) {
    const match = /(?:complexity of |statements \()(\d+)/u.exec(diagnostic.message);
    if (!match) {
      errors.push(`Cannot interpret ${diagnostic.code}: ${diagnostic.message}`);
      continue;
    }
    const key = `${diagnostic.filename}:${diagnostic.code}:${diagnostic.message.replace(match[1]!, "#")}`;
    const count = Number(match[1]);
    if (seen.has(key) || count > (baseline[key] ?? 0))
      errors.push(
        `${diagnostic.filename}: ${diagnostic.message} Split the function or reduce its complexity.`,
      );
    if (baseline[key] !== undefined && count < baseline[key]!)
      errors.push(
        `Set the baseline for ${key} to ${count} in tooling/function-limits-baseline.json.`,
      );
    seen.add(key);
  }
  for (const key of Object.keys(baseline))
    if (!seen.has(key))
      errors.push(`Remove stale baseline ${key} from tooling/function-limits-baseline.json.`);
  return errors;
}

if (import.meta.main) {
  const root = fileURLToPath(new URL("..", import.meta.url));
  const result = spawnSync(
    process.execPath,
    ["node_modules/oxlint/bin/oxlint", "-c", "tooling/function-limits.json", "-f", "json", "."],
    { cwd: root, encoding: "utf8" },
  );
  if (result.error) throw result.error;
  if (result.status !== 0) {
    process.stderr.write(result.stdout + result.stderr);
    process.exit(result.status ?? 1);
  }
  const diagnostics = (JSON.parse(result.stdout) as { diagnostics: Diagnostic[] }).diagnostics;
  const baseline = JSON.parse(
    readFileSync(join(root, "tooling/function-limits-baseline.json"), "utf8"),
  ) as Baseline;
  const errors = checkLimits(diagnostics, baseline);
  for (const error of errors) console.error(error);
  if (errors.length) process.exitCode = 1;
}
