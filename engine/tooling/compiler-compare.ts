import { cpSync, mkdirSync, mkdtempSync, realpathSync, rmSync, writeFileSync } from "node:fs";
import { basename, dirname, isAbsolute, join, relative, resolve, sep } from "node:path";
import process from "node:process";

import {
  copySources,
  digest,
  manifest,
  proposal,
  stageCandidate,
} from "./compiler-compare-inputs.ts";
import { ids, runProcess, runTrial, type Trial } from "./compiler-compare-run.ts";

const versionPin = /^\d+\.\d+\.\d+(?:-[\da-z.-]+)?$/iu;
type Status = "green" | "parity-failure" | "inconclusive";
type Options = { root: string; output: string; version: string; signal?: AbortSignal };
type Report = {
  status: Status;
  baseline: string;
  candidate: string;
  trials: Trial[];
  before: Record<string, string>;
  after: Record<string, string>;
  reason?: string;
};

const message = (error: unknown) => (error instanceof Error ? error.message : String(error));
const json = (value: unknown) => JSON.stringify(value, null, 2) + "\n";

function decide(trials: Trial[], agreed: boolean): { status: Status; reason?: string } {
  const [baseline, first, second] = trials;
  if (
    baseline?.status === "green" &&
    first?.status === "green" &&
    second?.status === "green" &&
    agreed
  )
    return { status: "green" };
  if (
    baseline?.status === "green" &&
    first?.status === "divergence" &&
    second?.status === "divergence" &&
    json(first.failure) === json(second.failure)
  )
    return { status: "parity-failure" };
  return {
    status: "inconclusive",
    reason:
      trials.find((trial) => trial.reason !== undefined)?.reason ??
      "Baseline or paired candidate results did not agree",
  };
}

function writeReport(destination: string, report: Report, patch: string): void {
  const { baseline, candidate, trials } = report;
  const failure = trials[1]?.failure;
  if (report.status === "parity-failure" && failure !== undefined) {
    const { needsNative, cwd = "engine", ...repro } = failure;
    const setup =
      needsNative === true
        ? { cwd: "engine", argv: ["node", "tooling/native-build.ts", "native", "./orch-compare"] }
        : undefined;
    writeFileSync(
      join(destination, "minimal-repro.json"),
      json({
        baseline,
        candidate,
        cwd,
        ...(setup !== undefined && { setup }),
        ...repro,
      }),
    );
    writeFileSync(
      join(destination, "upstream-issue.md"),
      [
        `# scriptc ${candidate} diverges on ${failure.args.join(" ")}`,
        "",
        `Baseline ${baseline} passed. Both isolated candidate runs reproduced the same divergence.`,
        "See minimal-repro.json for the command and diagnostic. Run it in the specified directory with the stated compiler and matching runtime packs.",
        "",
      ].join("\n"),
    );
  }
  if (report.status === "green") writeFileSync(join(destination, "candidate.patch"), patch);
  writeFileSync(join(destination, "report.json"), json(report));
}

export async function compareCompiler(options: Options, run = runProcess): Promise<Report> {
  const { version, signal } = options;
  if (!versionPin.test(version)) throw new Error("Supply an exact scriptc version");
  const root = realpathSync(options.root);
  const output = resolve(options.output);
  const destination = join(realpathSync(dirname(output)), basename(output));
  const path = relative(root, destination);
  if (path === "" || (!path.startsWith(".." + sep) && path !== ".." && !isAbsolute(path)))
    throw new Error("The new output directory must be outside the source tree");
  const baseline = manifest(root, "engine/package.json").devDependencies.scriptc;
  if (baseline === undefined || !versionPin.test(baseline))
    throw new Error("Expected an exact baseline scriptc pin");

  if (version === baseline)
    throw new Error(`Candidate equals baseline (${baseline}); choose a different version`);

  const before = digest(root);
  mkdirSync(destination);
  const scratch = mkdtempSync(join(destination, ".work-"));
  const original = join(scratch, "source");
  const trials: Trial[] = [];
  let patch = "";
  let decision: { status: Status; reason?: string };
  try {
    copySources(root, original);
    if (json(digest(original)) !== json(before))
      throw new Error("Source pins changed during snapshot");
    for (const id of ids) {
      signal?.throwIfAborted();
      const checkout = join(scratch, id);
      cpSync(original, checkout, { recursive: true });
      const resolvePins = id !== "baseline";
      if (resolvePins) stageCandidate(checkout, baseline, version);
      trials.push(await runTrial(id, checkout, resolvePins, run, signal));
    }
    signal?.throwIfAborted();
    const candidate = join(scratch, "candidate-1");
    const agreed = json(digest(candidate)) === json(digest(join(scratch, "candidate-2")));
    decision = decide(trials, agreed);
    if (decision.status === "green") patch = proposal(original, candidate);
  } catch (error) {
    decision = { status: "inconclusive", reason: message(error) };
  } finally {
    rmSync(scratch, { recursive: true, force: true });
  }
  const after = digest(root);
  if (json(before) !== json(after))
    decision = { status: "inconclusive", reason: "Source pins changed during comparison" };
  const report: Report = { ...decision, baseline, candidate: version, trials, before, after };
  writeReport(destination, report, patch);
  return report;
}

async function main(): Promise<void> {
  const [version, output, extra] = process.argv.slice(2);
  if (version === undefined || output === undefined || extra !== undefined)
    throw new Error(
      "Usage: node tooling/compiler-compare.ts <exact-scriptc-version> <new-output-directory>",
    );
  const abort = new AbortController();
  process.once("SIGINT", () => abort.abort(new Error("Interrupted by SIGINT")));
  process.once("SIGTERM", () => abort.abort(new Error("Interrupted by SIGTERM")));
  const root = realpathSync(new URL("../..", import.meta.url));
  const report = await compareCompiler({ root, output, version, signal: abort.signal });
  process.stdout.write(json(report));
  process.exitCode = report.status === "green" ? 0 : report.status === "parity-failure" ? 1 : 2;
}

if (import.meta.main) {
  try {
    await main();
  } catch (error) {
    console.error(message(error));
    process.exitCode = 2;
  }
}
