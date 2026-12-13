import { globSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { join } from "node:path";

const baseline = "tooling/max-lines-baseline";
const suffix = ".max-lines";

const limits = { source: 400, test: 600 };

function readBound(path: string) {
  const value = readFileSync(path, "utf8").trim();
  const conflict =
    /^<<<<<<<[^\n]*\n(\d+)\n(?:\|{7}[^\n]*\n\d+\n)?=======\n(\d+)\n>>>>>>>[^\n]*$/u.exec(value);
  return {
    bound: conflict ? Math.min(Number(conflict[1]), Number(conflict[2])) : Number(value),
    conflict: Boolean(conflict),
  };
}

export function checkSizes(root: string, write = false): string[] {
  const warnings: string[] = [];
  const files = globSync("**/*.{ts,mts,cts,tsx,mjs}", {
    cwd: root,
    exclude: ["**/node_modules/**"],
  });
  const fragments = new Set(globSync(baseline + "/**/*" + suffix, { cwd: root }));
  for (const file of files) {
    const limit = /\.test\.[^.]+$/u.test(file) ? limits.test : limits.source;
    const source = readFileSync(join(root, file), "utf8");
    const count = source.split("\n").length - Number(source.endsWith("\n"));
    if (count <= limit) continue;
    const fragment = join(baseline, file + suffix);
    const path = join(root, fragment);
    const { bound: previous, conflict } = fragments.delete(fragment)
      ? readBound(path)
      : { bound: limit, conflict: false };
    if (!Number.isSafeInteger(previous) || previous < limit) {
      warnings.push(`Remove invalid ${fragment} and run pnpm -C engine lint.`);
      continue;
    }
    if (count > previous)
      warnings.push(`Split engine/${file} (${count} lines) to at most ${previous} lines.`);
    if (count < previous || conflict) {
      const target = Math.min(previous, count);
      if (write) writeFileSync(path, target + "\n");
      else warnings.push(`Set ${fragment} to ${target} with pnpm -C engine baseline.`);
    }
  }
  for (const stale of fragments) {
    if (write) rmSync(join(root, stale));
    else warnings.push(`Remove stale ${stale} with pnpm -C engine baseline.`);
  }
  return warnings;
}

if (import.meta.main) {
  for (const message of checkSizes(
    join(import.meta.dirname, ".."),
    process.argv.includes("--write"),
  ))
    console.warn("max-lines: " + message);
}
