import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import process from "node:process";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

import { runProcess } from "./compiler-compare-run.ts";
import { compareCompiler } from "./compiler-compare.ts";

void test("compiler comparison CLI exits inconclusive when pnpm is missing", (t) => {
  const scratch = mkdtempSync(join(tmpdir(), "ao-compiler-cli-"));
  t.after(() => rmSync(scratch, { recursive: true, force: true }));
  const output = join(scratch, "report");
  const script = fileURLToPath(new URL("./compiler-compare.ts", import.meta.url));
  // Exercise the exit status and report contract through the real CLI without installing dependencies.
  const processResult = spawnSync(
    process.execPath,
    [script, "0.0.0-compiler-compare-test", output],
    {
      env: { HOME: scratch, PATH: scratch },
      encoding: "utf8",
    },
  );
  assert.equal(processResult.status, 2, processResult.stderr);
  const report = readFileSync(join(output, "report.json"), "utf8");
  assert.equal(processResult.stdout, report);
  assert.match(report, /"status": "inconclusive"/u);
  assert.match(report, /spawn pnpm ENOENT/u);
});

void test("real runner distinguishes exit 1 from a terminated child", async () => {
  const options = {
    trial: "candidate-1" as const,
    cwd: process.cwd(),
    env: process.env,
    file: "/bin/sh",
  };
  // Launch POSIX children to exercise the exit and signal values returned by Node's execFile.
  const exited = await runProcess({ ...options, args: ["-c", "printf divergence; exit 1"] });
  const interrupted = await runProcess({ ...options, args: ["-c", 'kill -TERM "$$"'] });
  assert.equal(exited.status, 1);
  assert.ok(exited.signal === undefined || exited.signal === null);
  assert.equal(exited.stdout, "divergence");
  assert.equal(interrupted.status, null);
  assert.equal(interrupted.signal, "SIGTERM");
});

const candidate = process.env.AO_TEST_COMPILER_COMPARE;
if (candidate !== undefined && candidate !== "") {
  void test("real native comparison with an explicit candidate", async (t) => {
    const scratch = mkdtempSync(join(tmpdir(), "ao-compiler-real-"));
    t.after(() => rmSync(scratch, { recursive: true, force: true }));
    const root = fileURLToPath(new URL("../..", import.meta.url));
    // Real compiler builds and native parity checks exercise subprocesses and the package registry.
    const report = await compareCompiler({
      root,
      version: candidate,
      output: join(scratch, "report"),
    });
    assert.equal(report.status, "green", JSON.stringify(report));
  });
}
