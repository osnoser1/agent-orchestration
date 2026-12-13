import { spawnSync } from "node:child_process";
import { globSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

type Diagnostic = {
  filename: string;
  code: string;
  message: string;
  labels: { span: { line: number; column: number } }[];
};
type Baseline = Record<string, number>;
const directory = "tooling/function-limits-baseline";
const suffix = ".json";

export function identity(diagnostic: Diagnostic) {
  const match = /^(.*?) (?:has a complexity of (\d+)|has too many statements \((\d+)\))/u.exec(
    diagnostic.message,
  );
  const position = diagnostic.labels[0]?.span;
  if (
    !match ||
    !position ||
    !Number.isSafeInteger(position.line) ||
    !Number.isSafeInteger(position.column)
  )
    throw new Error(`Cannot interpret ${diagnostic.code}: ${diagnostic.message}`);
  return {
    key: `${diagnostic.code}:${match[1]}:${position.line}:${position.column}`,
    count: Number(match[2] ?? match[3]),
  };
}

// Conflict sides are complete JSON after substituting every hunk. Deletions win too.
export function readBaseline(text: string): { values: Baseline; conflict: boolean } {
  const marker =
    /^<<<<<<<[^\n]*\n([\s\S]*?)(?:^\|{7}[^\n]*\n[\s\S]*?)?^=======\n([\s\S]*?)^>>>>>>>[^\n]*(?:\n|$)/gmu;
  const conflict = /^<<<<<<<[^\n]*$/mu.test(text);
  const parse = (side: number) =>
    JSON.parse(text.replaceAll(marker, (_all, a: string, b: string) => (side ? b : a))) as Baseline;
  const left = parse(0);
  const right = conflict ? parse(1) : left;
  if (
    !left ||
    !right ||
    Array.isArray(left) ||
    Array.isArray(right) ||
    typeof left !== "object" ||
    typeof right !== "object"
  )
    throw new Error("expected a JSON object");
  const values: Baseline = {};
  for (const [key, value] of Object.entries(left)) {
    if (!Number.isSafeInteger(value) || value <= 0) throw new Error(`invalid bound for ${key}`);
    if (Object.hasOwn(right, key)) {
      if (!Number.isSafeInteger(right[key]) || right[key]! <= 0)
        throw new Error(`invalid bound for ${key}`);
      values[key] = Math.min(value, right[key]!);
    }
  }
  for (const [key, value] of Object.entries(right))
    if (!Number.isSafeInteger(value) || value <= 0) throw new Error(`invalid bound for ${key}`);
  return { values, conflict };
}

export function checkLimits(root: string, diagnostics: Diagnostic[]): string[] {
  const errors: string[] = [];
  const fragments = new Set(globSync(`${directory}/**/*${suffix}`, { cwd: root }));
  const grouped = new Map<string, Diagnostic[]>();
  for (const diagnostic of diagnostics) {
    const list = grouped.get(diagnostic.filename) ?? [];
    list.push(diagnostic);
    grouped.set(diagnostic.filename, list);
  }
  for (const [file, items] of grouped) {
    const fragment = `${directory}/${file}${suffix}`;
    let baseline: Baseline = {};
    if (fragments.delete(fragment)) {
      try {
        const parsed = readBaseline(readFileSync(join(root, fragment), "utf8"));
        baseline = parsed.values;
        if (parsed.conflict) errors.push(`Resolve ${fragment} to ${JSON.stringify(baseline)}.`);
      } catch (error) {
        errors.push(`Fix invalid ${fragment}: ${String(error)}`);
        continue;
      }
    }
    const seen = new Set<string>();
    for (const diagnostic of items) {
      let item: ReturnType<typeof identity>;
      try {
        item = identity(diagnostic);
      } catch (error) {
        errors.push(String(error));
        continue;
      }
      if (seen.has(item.key) || item.count > (baseline[item.key] ?? 0))
        errors.push(
          `${file}:${item.key}: ${diagnostic.message} Split the function or reduce its complexity.`,
        );
      else if (item.count < baseline[item.key]!)
        errors.push(`Set ${JSON.stringify(item.key)} to ${item.count} in ${fragment}.`);
      seen.add(item.key);
    }
    for (const key of Object.keys(baseline))
      if (!seen.has(key)) errors.push(`Remove stale ${JSON.stringify(key)} from ${fragment}.`);
  }
  for (const stale of fragments) errors.push(`Remove stale ${stale}.`);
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
  const errors = checkLimits(root, diagnostics);
  for (const error of errors) console.error(error);
  if (errors.length) process.exitCode = 1;
}
