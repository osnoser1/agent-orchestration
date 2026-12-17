import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import process from "node:process";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

import { manifest } from "./compiler-compare-inputs.ts";
import { compareCompiler } from "./compiler-compare.ts";

void test("compiler comparison CLI exits inconclusive when pnpm is missing", (t) => {
  const scratch = mkdtempSync(join(tmpdir(), "ao-compiler-cli-"));
  t.after(() => rmSync(scratch, { recursive: true, force: true }));
  const output = join(scratch, "report");
  const script = fileURLToPath(new URL("./compiler-compare.ts", import.meta.url));
  // Exercise the exit status and report contract through the real CLI without installing dependencies.
  const processResult = spawnSync(process.execPath, [script, "0.5.2", output], {
    env: { HOME: scratch, PATH: scratch },
    encoding: "utf8",
  });
  assert.equal(processResult.status, 2, processResult.stderr);
  const report = readFileSync(join(output, "report.json"), "utf8");
  assert.equal(processResult.stdout, report);
  assert.match(report, /"status": "inconclusive"/u);
  assert.match(report, /spawn pnpm ENOENT/u);
});

if (process.env.AO_TEST_COMPILER_COMPARE === "1") {
  void test("pinned compiler passes both sides of a real native comparison", async (t) => {
    const scratch = mkdtempSync(join(tmpdir(), "ao-compiler-real-"));
    t.after(() => rmSync(scratch, { recursive: true, force: true }));
    const root = fileURLToPath(new URL("../..", import.meta.url));
    const version = manifest(root, "engine/package.json").devDependencies.scriptc;
    assert.ok(version !== undefined);
    // Real compiler builds and native parity checks exercise subprocesses and the package registry.
    const report = await compareCompiler({ root, version, output: join(scratch, "report") });
    assert.equal(report.status, "green", JSON.stringify(report));
  });
}
