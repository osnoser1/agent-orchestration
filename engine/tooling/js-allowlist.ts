import { readdirSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

// The hook must start before TypeScript stripping initializes.
export const allowedJavaScript: Record<string, string> = {
  "tooling/guard/pre-tool-use.mjs": "Avoid type-stripper startup before the compile cache.",
};

export function checkJavaScript(root: string, allowlist = allowedJavaScript): string[] {
  const errors: string[] = [];
  function visit(directory: string) {
    for (const entry of readdirSync(join(root, directory), { withFileTypes: true })) {
      if (entry.name === "node_modules") continue;
      const file = join(directory, entry.name);
      if (entry.isDirectory()) visit(file);
      else if (/\.(?:js|mjs|cjs)$/u.test(file) && (allowlist[file]?.trim() ?? "") === "")
        errors.push(
          `engine/${file}: convert to .ts or add an entry with a reason to tooling/js-allowlist.ts.`,
        );
    }
  }
  visit("");
  return errors;
}

if (import.meta.main) {
  const errors = checkJavaScript(fileURLToPath(new URL("..", import.meta.url)));
  for (const error of errors) console.error(error);
  if (errors.length) process.exitCode = 1;
}
