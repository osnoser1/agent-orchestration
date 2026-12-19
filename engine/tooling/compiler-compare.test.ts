import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join, sep } from "node:path";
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

type Fault =
  | "divergence"
  | "interrupt"
  | "network"
  | "missing"
  | "wire"
  | "different-lock"
  | "green"
  | "unstructured"
  | "hook-exit"
  | "hook-stderr"
  | "hook-path"
  | "hook-path-difference"
  | "daemon"
  | "bridge"
  | "projection"
  | "projection-infra";

const failure = (stderr: string, stdout = "") =>
  Promise.resolve({ status: 1, signal: null, stderr, stdout });

function hookResult(fault: Fault, native: boolean, root: string) {
  const ok = '{"ok":true}';
  if (fault === "hook-exit" && native) return failure("", ok);
  const stdout =
    fault === "hook-path" || fault === "hook-path-difference"
      ? join(root, "fixture", native && fault === "hook-path-difference" ? "changed" : "expected")
      : fault === "wire" && native
        ? '{"changed":true}'
        : ok;
  const stderr = fault === "hook-stderr" && native ? "different stderr" : "";
  return Promise.resolve({ status: 0, stdout, stderr });
}

function coverageResult(fault: Fault): ReturnType<RunCommand> {
  const mismatch = JSON.stringify({
    schema: "scriptc-diagnostics",
    schemaVersion: 1,
    command: "coverage",
    diagnostics: [{ category: "divergence", message: "fixture divergence" }],
  });
  if (fault === "interrupt")
    return Promise.resolve({ status: null, signal: "SIGTERM", stdout: mismatch, stderr: "" });
  if (fault === "divergence") return failure("", mismatch);
  if (fault === "unstructured") return failure("unstructured coverage error");
  return Promise.resolve({ status: 0, stdout: "", stderr: "" });
}

function commands(faults: [Fault, Fault], baseline: Fault = "green") {
  const calls: string[] = [];
  const run: RunCommand = (command) => {
    const { cwd, args, file, trial } = command;
    calls.push(trial + ":" + args.join(" "));
    const fault = trial === "baseline" ? baseline : faults[trial === "candidate-1" ? 0 : 1];
    const lock = join(cwd, "pnpm-lock.yaml");
    if (args.includes("--lockfile-only"))
      writeFileSync(
        lock,
        readFileSync(lock, "utf8").replace(
          "0.5.2",
          fault === "different-lock" ? "0.5.3-other" : "0.5.3",
        ),
      );
    if (fault === "network" && file === "pnpm") return failure("ERR_PNPM_FETCH_503");
    if (fault === "missing" && file === "pnpm")
      return Promise.reject(new Error("spawn pnpm ENOENT"));
    if (args.includes("hook") && args.includes("probe"))
      return hookResult(fault, file === "./orch-compare", dirname(cwd));
    if (fault === "daemon" && args.includes("tooling/daemon-client-benchmark.ts"))
      return failure("daemon reply differs at " + cwd + sep + "fixture");
    if (fault === "bridge" && args.includes("tooling/bridge_checks.py"))
      return failure("bridge reply differs at " + cwd + sep + "fixture");
    if (args.includes("unittest")) {
      if (fault === "projection") return failure("FAIL: test_vector\nRan 4 tests in 0.1s");
      if (fault === "projection-infra")
        return failure("FileNotFoundError: [Errno 2] No such file or directory: 'zig'");
    }
    if (args.includes("coverage")) return coverageResult(fault);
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
  for (const { id } of report.trials) {
    const steps = calls.filter((call) => call.startsWith(id + ":"));
    const parity = [
      "coverage src/native.ts",
      "hook probe",
      "coverage tooling/projection-parity.ts",
      "coverage src/index-store/entry.ts",
      "tooling/daemon-client-benchmark.ts check",
      "tooling/bridge_checks.py",
      "-m unittest tests.test_projection_vectors tests.test_projection_recovery",
    ];
    for (const check of parity)
      assert.ok(
        steps.some((step) => step.includes(check)),
        id + " missing " + check,
      );
    assert.equal(steps.filter((step) => step.includes("hook probe")).length, 2);
  }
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

for (const fault of ["daemon", "bridge", "projection", "hook-exit", "hook-stderr"] as const) {
  void test("B8: matching failures are parity evidence for " + fault, async (t) => {
    const fixture = setup(t);
    const { run } = commands([fault, fault]);
    const report = await compareCompiler(fixture, run);
    assert.equal(report.status, "parity-failure", JSON.stringify(report.trials));
    assert.equal(existsSync(join(fixture.output, "minimal-repro.json")), true);
    assert.equal(existsSync(join(fixture.output, "upstream-issue.md")), true);
  });
}

void test("B8: hook evidence ignores paths but preserves differences", async (t) => {
  const matching = setup(t);
  const { run } = commands(["hook-path", "hook-path"]);
  assert.equal((await compareCompiler(matching, run)).status, "green");

  const differing = setup(t);
  const report = await compareCompiler(
    differing,
    commands(["hook-path-difference", "hook-path-difference"]).run,
  );
  assert.equal(report.status, "parity-failure");
  const repro = readFileSync(join(differing.output, "minimal-repro.json"), "utf8");
  assert.match(repro, /fixture.*changed/u);
  assert.ok(!repro.includes(differing.output));
});

void test("B9: a candidate matching the baseline is rejected before setup", async (t) => {
  const fixture = setup(t);
  const { run, calls } = commands(["green", "green"]);
  await assert.rejects(
    compareCompiler({ ...fixture, version: "0.5.2" }, run),
    /candidate equals baseline/iu,
  );
  assert.deepEqual(calls, []);
  assert.equal(existsSync(fixture.output), false);
});

void test("B9: unstructured coverage errors, infrastructure failures and a red baseline are inconclusive", async (t) => {
  for (const { candidate, baseline } of [
    { candidate: "unstructured", baseline: "green" },
    { candidate: "projection-infra", baseline: "green" },
    { candidate: "divergence", baseline: "divergence" },
  ] as const) {
    const fixture = setup(t);
    const { run } = commands([candidate, candidate], baseline);
    const report = await compareCompiler(fixture, run);
    assert.equal(report.status, "inconclusive", baseline + "/" + candidate);
    assert.equal(existsSync(join(fixture.output, "minimal-repro.json")), false);
  }
});

void test("B9: cancellation after the final command withholds the proposal", async (t) => {
  const fixture = setup(t);
  const abort = new AbortController();
  const { run } = commands(["green", "green"]);
  const original = abort.signal.throwIfAborted.bind(abort.signal);
  let finalReply = false;
  t.mock.method(abort.signal, "throwIfAborted", () => {
    original();
    if (finalReply) {
      finalReply = false;
      queueMicrotask(() => abort.abort(new Error("late cancellation")));
    }
  });
  const runner: RunCommand = async (command) => {
    const result = await run(command);
    finalReply = command.trial === "candidate-2" && command.args.includes("unittest");
    return result;
  };
  const report = await compareCompiler({ ...fixture, signal: abort.signal }, runner);
  assert.equal(report.status, "inconclusive");
  assert.match(report.reason ?? "", /late cancellation/u);
  assert.equal(existsSync(join(fixture.output, "candidate.patch")), false);
});
