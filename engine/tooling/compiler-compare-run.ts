import { execFile } from "node:child_process";
import { mkdirSync } from "node:fs";
import { delimiter, join, sep } from "node:path";
import process from "node:process";

import { cross } from "./compiler-compare-inputs.ts";

export const ids = ["baseline", "candidate-1", "candidate-2"] as const;
type TrialId = (typeof ids)[number];
type Command = {
  trial: TrialId;
  cwd: string;
  env: NodeJS.ProcessEnv;
  file: string;
  args: string[];
  signal?: AbortSignal;
  stdin?: string;
};
type Result = { status: number | null; signal?: NodeJS.Signals; stdout: string; stderr: string };
export type RunCommand = (command: Command) => Promise<Result>;
type Failure = { file: string; args: string[]; evidence: string; stdin?: string };
export type Trial = {
  id: TrialId;
  status: "green" | "divergence" | "inconclusive";
  buildMs: number | null;
  parityMs: number | null;
  failure?: Failure;
  reason?: string;
};

const message = (error: unknown) => (error instanceof Error ? error.message : String(error));
const json = (value: unknown) => JSON.stringify(value, null, 2) + "\n";

function coverageFailure(result: Result): string | undefined {
  if (result.status !== 1) return undefined;
  try {
    const report = JSON.parse(result.stdout) as {
      schema?: string;
      schemaVersion?: number;
      command?: string;
      diagnostics?: {
        category?: string;
        severity?: string;
        code?: string;
        file?: string;
        message?: string;
      }[];
    };
    if (
      report.schema !== "scriptc-diagnostics" ||
      report.schemaVersion !== 1 ||
      report.command !== "coverage"
    )
      return undefined;
    const evidence = report.diagnostics?.find(
      (item) =>
        item.category === "divergence" ||
        (item.category === "unsupported" && item.severity === "error"),
    );
    if (evidence !== undefined) return json(evidence).trim();
  } catch {
    // A failed command without structured divergence evidence is inconclusive.
  }
  return undefined;
}

export const runProcess: RunCommand = ({ file, args, cwd, env, signal, stdin }) =>
  new Promise((done, fail) => {
    const child = execFile(
      file,
      args,
      { cwd, env, signal, timeout: 600_000, encoding: "utf8", maxBuffer: 8 << 20 },
      (error, stdout, stderr) => {
        if (error === null) done({ status: 0, stdout, stderr });
        else if (error.signal !== undefined)
          done({ status: null, signal: error.signal, stdout, stderr });
        else if (typeof error.code === "number") done({ status: error.code, stdout, stderr });
        else fail(new Error(error.message, { cause: error }));
      },
    );
    child.stdin?.on("error", (error: NodeJS.ErrnoException) => {
      if (error.code !== "EPIPE") fail(error);
    });
    child.stdin?.end(stdin);
  });

export async function runTrial(
  id: TrialId,
  root: string,
  resolvePins: boolean,
  run: RunCommand,
  signal?: AbortSignal,
): Promise<Trial> {
  const trial: Trial = { id, status: "inconclusive", buildMs: null, parityMs: null };
  const engine = join(root, "engine");
  const home = join(root, "home");
  mkdirSync(home);
  const env = {
    HOME: home,
    XDG_RUNTIME_DIR: home,
    PATH: [join(engine, "node_modules/.bin"), process.env.PATH ?? ""].join(delimiter),
    PYTHONDONTWRITEBYTECODE: "1",
    SCRIPTC_CHECKER_SERVER: "0",
    SCRIPTC_CODEGEN_SERVER: "0",
    SCRIPTC_STATE_DIR: join(home, "scriptc-state"),
    SCRIPTC_CACHE_DIR: join(home, "scriptc-cache"),
    ZIG_LOCAL_CACHE_DIR: join(home, "zig-local"),
    ZIG_GLOBAL_CACHE_DIR: join(home, "zig-global"),
  };
  async function step(
    file: string,
    args: string[],
    cwd = engine,
    extra: NodeJS.ProcessEnv = {},
    stdin?: string,
  ) {
    signal?.throwIfAborted();
    const result = await run({
      trial: id,
      cwd,
      file,
      args,
      env: { ...env, ...extra },
      ...(signal && { signal }),
      ...(stdin !== undefined && { stdin }),
    });
    signal?.throwIfAborted();
    if (result.signal !== undefined) throw new Error(file + " interrupted by " + result.signal);
    return result;
  }
  async function checked(
    file: string,
    args: string[],
    cwd?: string,
    extra?: NodeJS.ProcessEnv,
    stdin?: string,
  ) {
    const result = await step(file, args, cwd, extra, stdin);
    if (result.status !== 0)
      throw new Error(
        `${file} ${args.join(" ")} exited ${result.status}: ${(result.stderr || result.stdout).slice(-4000)}`,
      );
    return result;
  }
  async function timed(phase: "buildMs" | "parityMs", action: () => Promise<void>) {
    const start = performance.now();
    try {
      await action();
    } finally {
      trial[phase] = Math.round((trial[phase] ?? 0) + performance.now() - start);
    }
  }

  const binary = join(engine, "orch-compare");
  const coverageFlags = [
    "--node-islands",
    "off",
    "--fail-on",
    "divergences",
    "--print",
    "diagnostics",
  ];
  const scriptc = "node_modules/.bin/scriptc";
  async function coverage(entry: string) {
    const args = ["coverage", entry, ...coverageFlags];
    const result = await step(scriptc, args);
    if (result.status === 0) return undefined;
    const evidence = coverageFailure(result)?.replaceAll(root + sep, "");
    if (evidence === undefined)
      throw new Error(
        `Coverage for ${entry} exited ${result.status}: ${(result.stderr || result.stdout).slice(-4000)}`,
      );
    return { file: scriptc, args, evidence };
  }

  async function hookProbe() {
    const stdin = '{"event":"probe"}';
    const args = ["hook", "probe"];
    const expected = await checked(
      "python3",
      ["-I", "../skills/agent-orchestration/scripts/orch.py", ...args],
      engine,
      {},
      stdin,
    );
    const actual = await checked("./orch-compare", args, engine, {}, stdin);
    if (actual.stdout !== expected.stdout || actual.stderr !== expected.stderr) {
      return { file: "./orch-compare", args, stdin, evidence: json({ expected, actual }) };
    }
    return undefined;
  }

  let failure: Failure | undefined;
  try {
    for (const dir of [engine, join(root, cross)]) {
      const flags = ["install", "--store-dir", join(root, "pnpm-store")];
      if (resolvePins) await checked("pnpm", [...flags, "--lockfile-only"], dir);
      await checked("pnpm", [...flags, "--frozen-lockfile"], dir);
    }
    await timed("parityMs", async () => {
      failure = await coverage("src/native.ts");
    });
    if (failure === undefined) {
      await timed("buildMs", async () => {
        await checked(process.execPath, ["tooling/native-build.ts", "native", binary]);
      });
      await timed("parityMs", async () => {
        failure = await hookProbe();
        if (failure !== undefined) return;
        for (const entry of ["tooling/projection-parity.ts", "src/index-store/entry.ts"]) {
          failure = await coverage(entry);
          if (failure !== undefined) return;
        }
        await checked(process.execPath, [
          "tooling/daemon-client-benchmark.ts",
          "check",
          "--orch",
          binary,
        ]);
        await checked("python3", ["-I", "tooling/bridge_checks.py", binary]);
        await checked(
          "python3",
          ["-m", "unittest", "tests.test_projection_vectors", "tests.test_projection_recovery"],
          root,
          { PROJECTION_NATIVE: "1" },
        );
      });
    }
    if (failure !== undefined) trial.failure = failure;
    trial.status = failure === undefined ? "green" : "divergence";
  } catch (error) {
    trial.reason = message(error).replaceAll(root + sep, "");
  }
  return trial;
}
