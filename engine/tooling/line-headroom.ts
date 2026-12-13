import { spawnSync } from "node:child_process";
import { lstatSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

export function headroom(root: string, files: string[]): string[] {
  const warnings: string[] = [];
  for (const file of new Set(files)) {
    if (!/^engine\/.*\.(?:ts|mts|cts|tsx)$/u.test(file)) continue;
    const path = join(root, file);
    try {
      if (!lstatSync(path).isFile()) continue;
      const source = readFileSync(path, "utf8");
      const count = source.split("\n").length - Number(source.endsWith("\n"));
      const limit = /\.test\.[^.]+$/u.test(file) ? 600 : 400;
      if (count * 100 > limit * 90)
        warnings.push(
          `warning: line-headroom: ${file}: ${count} lines, limit ${limit}; action: split ${file} by responsibility in a separate refactor PR before adding code`,
        );
    } catch {
      continue;
    }
  }
  return warnings;
}

if (import.meta.main) {
  const root = fileURLToPath(new URL("../..", import.meta.url));
  const git = (...args: string[]) => spawnSync("git", args, { cwd: root, encoding: "utf8" });
  const base = git("merge-base", "--", "origin/main", "HEAD");
  if (base.status === 0) {
    const changed = git("diff", "--name-only", "--no-renames", "-z", base.stdout.trim(), "--");
    const untracked = git("ls-files", "--others", "--exclude-standard", "-z");
    if (changed.status === 0 && untracked.status === 0)
      for (const warning of headroom(root, (changed.stdout + untracked.stdout).split("\0")))
        console.warn(warning);
    else
      console.warn(
        "warning: line-headroom: cannot list changed files; action: check git status and rerun pnpm -C engine lint.",
      );
  } else
    console.warn(
      "warning: line-headroom: cannot find origin/main merge base; action: fetch origin/main and rerun pnpm -C engine lint.",
    );
}
