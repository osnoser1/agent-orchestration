import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";

type Diagnostic = {
  filename: string;
  message: string;
  labels: { span: { line: number; column: number } }[];
};

export function checkLimits(diagnostics: Diagnostic[]): string[] {
  return diagnostics.map((item) => {
    const position = item.labels[0]?.span;
    return `${item.filename}:${position?.line ?? 0}:${position?.column ?? 0}: ${item.message} Split the function to meet the limit.`;
  });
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
    process.exitCode = result.status ?? 1;
  } else {
    const diagnostics = (JSON.parse(result.stdout) as { diagnostics: Diagnostic[] }).diagnostics;
    const errors = checkLimits(diagnostics);
    for (const error of errors) console.error(error);
    if (errors.length) process.exitCode = 1;
  }
}
