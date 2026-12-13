import { spawnSync } from "node:child_process";
import { globSync, readFileSync } from "node:fs";

const files = globSync("**/*.test.ts", { exclude: ["**/node_modules/**"] }).sort();
const fragments = globSync("tooling/test-timing/exemptions/**/*.json").sort();
const exemptions = [];
for (const path of fragments) {
  try {
    const item = JSON.parse(readFileSync(path, "utf8"));
    if (
      typeof item.path !== "string" ||
      !files.includes(item.path) ||
      typeof item.rule !== "string" ||
      !Number.isSafeInteger(item.line) ||
      item.line < 1 ||
      typeof item.request !== "string" ||
      !item.request.trim()
    )
      throw new Error("invalid fragment");
    exemptions.push({ ...item, fragment: path, matched: false });
  } catch {
    console.warn(`test-timing: Fix or remove invalid exemption ${path}.`);
  }
}
if (files.length) {
  const result = spawnSync(
    process.execPath,
    [
      "node_modules/oxlint/bin/oxlint",
      "-c",
      "tooling/test-timing/oxlint.json",
      "-f",
      "json",
      ...files,
    ],
    { encoding: "utf8" },
  );
  if (result.error) throw result.error;
  if (result.status !== 0) {
    process.stderr.write(result.stdout + result.stderr);
    process.exitCode = result.status ?? 1;
  } else {
    const { diagnostics } = JSON.parse(result.stdout);
    for (const diagnostic of diagnostics) {
      const line = diagnostic.labels?.[0]?.span?.line;
      const rule = /^test-timing\(([^)]+)\)$/u.exec(diagnostic.code)?.[1];
      const exemption = exemptions.find(
        (item) => item.path === diagnostic.filename && item.line === line && item.rule === rule,
      );
      if (exemption) exemption.matched = true;
      else
        console.warn(`${diagnostic.filename}:${line}: ${diagnostic.code}: ${diagnostic.message}`);
    }
    for (const item of exemptions)
      if (!item.matched) console.warn(`test-timing: Remove stale exemption ${item.fragment}.`);
  }
}
