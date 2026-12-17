import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { test, type TestContext } from "node:test";

import type { RunCommand } from "./compiler-compare-run.ts";
import { compareCompiler } from "./compiler-compare.ts";

const pins = {
  "engine/package.json": '{"devDependencies":{"scriptc":"0.5.2"}}\n',
  "engine/pnpm-lock.yaml": "scriptc: 0.5.2\n",
  "engine/pnpm-workspace.yaml": "allowBuilds:\n  scriptc@0.5.2: true\n",
  "engine/tooling/cross/package.json":
    '{"devDependencies":{"@scriptc/runtime-linux-x64-gnu":"0.5.2"}}\n',
  "engine/tooling/cross/pnpm-lock.yaml": "runtime-linux-x64-gnu: 0.5.2\n",
};

function setup(t: TestContext) {
  const space = mkdtempSync(join(tmpdir(), "ao-compiler-test-"));
  t.after(() => rmSync(space, { recursive: true, force: true }));
  const root = join(space, "source");
  const output = join(space, "report");
  for (const [file, contents] of Object.entries(pins)) {
    mkdirSync(dirname(join(root, file)), { recursive: true });
    writeFileSync(join(root, file), contents);
  }
  const digests = () =>
    Object.fromEntries(
      Object.keys(pins).map((file) => [
        file,
        createHash("sha256")
          .update(readFileSync(join(root, file)))
          .digest("hex"),
      ]),
    );
  return { root, output, version: "0.5.3", digests };
}

function commands(
  faults: (
    | "divergence"
    | "interrupt"
    | "network"
    | "missing"
    | "wire"
    | "different-lock"
    | "green"
  )[],
) {
  const calls: string[] = [];
  const run: RunCommand = (command) => {
    const { cwd, args, file, trial } = command;
    calls.push(trial + ":" + args.join(" "));
    const fault = trial === "baseline" ? "green" : faults[trial === "candidate-1" ? 0 : 1];
    const lock = join(cwd, "pnpm-lock.yaml");
    if (args.includes("--lockfile-only"))
      writeFileSync(
        lock,
        readFileSync(lock, "utf8").replace(
          "0.5.2",
          fault === "different-lock" ? "0.5.3-other" : "0.5.3",
        ),
      );
    if (fault === "network" && file === "pnpm")
      return Promise.resolve({ status: 1, stderr: "ERR_PNPM_FETCH_503", stdout: "" });
    if (fault === "missing" && file === "pnpm")
      return Promise.reject(new Error("spawn pnpm ENOENT"));
    if (args.includes("hook") && args.includes("probe")) {
      const stdout =
        fault === "wire" && file === "./orch-compare" ? '{"changed":true}' : '{"ok":true}';
      return Promise.resolve({ status: 0, stdout, stderr: "" });
    }
    if (args.includes("coverage")) {
      const mismatch = JSON.stringify({
        schema: "scriptc-diagnostics",
        schemaVersion: 1,
        command: "coverage",
        diagnostics: [{ category: "divergence", message: "fixture divergence" }],
      });
      if (fault === "interrupt")
        return Promise.resolve({ status: null, signal: "SIGTERM", stdout: mismatch, stderr: "" });
      if (fault === "divergence")
        return Promise.resolve({ status: 1, stdout: mismatch, stderr: "" });
    }
    return Promise.resolve({ status: 0, stdout: "", stderr: "" });
  };
  return { run, calls };
}

void test("B8: repeated candidate divergence emits repro and draft with the pins intact", async (t) => {
  const fixture = setup(t);
  const before = fixture.digests();
  const { run } = commands(["divergence", "divergence"]);
  const report = await compareCompiler(fixture, run);
  assert.equal(report.status, "parity-failure");
  assert.equal(report.trials.length, 3);
  assert.deepEqual(report.before, before);
  assert.deepEqual(report.after, before);
  assert.deepEqual(fixture.digests(), before);
  assert.match(
    readFileSync(join(fixture.output, "minimal-repro.json"), "utf8"),
    /fixture divergence/u,
  );
  assert.match(readFileSync(join(fixture.output, "upstream-issue.md"), "utf8"), /0\.5\.3/u);
  assert.equal(existsSync(join(fixture.output, "candidate.patch")), false);
});

void test("B9: two green candidate runs produce an exact proposal without editing pins", async (t) => {
  const fixture = setup(t);
  const before = fixture.digests();
  const { run, calls } = commands(["green", "green"]);
  const report = await compareCompiler(fixture, run);
  assert.equal(report.status, "green");
  assert.deepEqual(
    report.trials.map((trial) => trial.id),
    ["baseline", "candidate-1", "candidate-2"],
  );
  for (const trial of report.trials) {
    assert.ok(typeof trial.buildMs === "number");
    assert.ok(typeof trial.parityMs === "number");
  }
  assert.ok(calls.some((call) => call.startsWith("candidate-2:") && call.includes("coverage")));
  assert.deepEqual(fixture.digests(), before);
  const patch = readFileSync(join(fixture.output, "candidate.patch"), "utf8");
  for (const file of Object.keys(pins)) assert.ok(patch.includes("+++ b/" + file));
  assert.match(patch, /^\+scriptc: 0\.5\.3$/mu);
});

void test("B9: interruption overrides parity evidence from both runs", async (t) => {
  const fixture = setup(t);
  const { run } = commands(["divergence", "interrupt"]);
  const report = await compareCompiler(fixture, run);
  assert.equal(report.status, "inconclusive");
  assert.match(report.reason ?? "", /SIGTERM/u);
  assert.doesNotMatch(JSON.stringify(report), /parity-failure/u);
  assert.equal(existsSync(join(fixture.output, "candidate.patch")), false);
  assert.equal(existsSync(join(fixture.output, "minimal-repro.json")), false);
  assert.equal(existsSync(join(fixture.output, "upstream-issue.md")), false);
});

void test("B9: network, missing tools, and disagreeing trials stay inconclusive", async (t) => {
  for (const fault of ["network", "missing", "divergence", "different-lock"] as const) {
    const fixture = setup(t);
    const { run } = commands(["green", fault]);
    assert.equal((await compareCompiler(fixture, run)).status, "inconclusive");
    assert.equal(existsSync(join(fixture.output, "candidate.patch")), false);
  }
});

void test("B8: repeated semantic mismatches include the request and observed reply", async (t) => {
  const fixture = setup(t);
  const { run } = commands(["wire", "wire"]);
  const report = await compareCompiler(fixture, run);
  assert.equal(report.status, "parity-failure");
  const repro = readFileSync(join(fixture.output, "minimal-repro.json"), "utf8");
  assert.match(repro, /"stdin":/u);
  assert.match(repro, /changed/u);
});
