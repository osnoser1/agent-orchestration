import assert from "node:assert/strict";
import { spawn, spawnSync } from "node:child_process";
import { once } from "node:events";
import { mkdtempSync, rmSync, statSync } from "node:fs";
import { delimiter } from "node:path";
import process from "node:process";

import { query } from "./daemon-fixture.ts";

const root = process.cwd();
const entry = "tooling/daemon-client-probe.ts";
const check = process.argv[2] === "check";
const dir = mkdtempSync("/tmp/ao-daemon-bench-");
const binary = dir + "/client";
const env = {
  HOME: dir,
  XDG_RUNTIME_DIR: dir,
  PATH: [process.env.PATH, "/usr/bin", "/bin"].filter(Boolean).join(delimiter),
  PYTHONDONTWRITEBYTECODE: "1",
};
const raw = query(1);

function run(file: string, args: string[], options: { input?: string; env: NodeJS.ProcessEnv }) {
  const result = spawnSync(file, args, { ...options, encoding: "utf8", timeout: 30000 });
  if (result.error) throw result.error;
  assert.equal(result.status, 0, result.stderr || result.stdout);
  assert.equal(result.stderr, "");
  return result.stdout;
}

function stats(ns: number[]) {
  const sorted = ns.slice().sort((a, b) => a - b);
  return [0.5, 0.95, 0.99].map((p) => (sorted[Math.ceil(sorted.length * p) - 1] ?? 0) / 1e6);
}

function measure(label: string, command: string[], runNumber: number, reply: string): void {
  const invoke = (...args: string[]) =>
    run("nice", ["-n", "19", ...command, root, ...args], { env });
  const startup: number[] = [];
  const request: number[] = [];
  for (let i = 0; i < 20; i++) {
    let start = process.hrtime.bigint();
    invoke("startup");
    startup.push(Number(process.hrtime.bigint() - start));
    start = process.hrtime.bigint();
    assert.equal(invoke("request", raw), reply);
    request.push(Number(process.hrtime.bigint() - start));
  }
  const result = JSON.parse(invoke("bench", raw, "1000", "100")) as {
    samples: number[];
    reply: string;
  };
  assert.equal(result.samples.length, 1000);
  assert.equal(result.reply, reply);
  const rtt = stats(result.samples);
  console.log(
    JSON.stringify({
      runtime: label,
      run: runNumber,
      rtt_ms: rtt,
      startup_ms: stats(startup),
      end_to_end_ms: stats(request),
    }),
  );
  if (!check) assert.ok(rtt[0] !== undefined && rtt[0] < 1, `${label} p50 must be below 1 ms`);
}

async function benchmark(): Promise<void> {
  const worker = spawn(
    "nice",
    ["-n", "19", process.execPath, "src/cli.ts", "daemon", "--foreground"],
    {
      env,
      stdio: ["ignore", "pipe", "inherit"],
    },
  );
  const closed = once(worker, "close");
  try {
    const ready = once(worker.stdout, "data", { signal: AbortSignal.timeout(10000) });
    assert.match(String(await Promise.race([ready, closed])), /^listening /u);
    const reply = run("nice", ["-n", "19", "python3", "-I", "bridge.py"], { input: raw, env });
    for (let i = 1; i <= 3; i++) {
      if (check || i % 2 === 0) measure("compiled", [binary], i, reply);
      if (check) continue;
      measure("node", [process.execPath, entry], i, reply);
      if (i % 2 !== 0) measure("compiled", [binary], i, reply);
    }
  } finally {
    if (worker.exitCode === null && worker.signalCode === null) worker.kill();
    await closed;
  }
}

try {
  const start = process.hrtime.bigint();
  run(
    "node_modules/.bin/scriptc",
    [
      "build",
      entry,
      "--node-islands",
      "off",
      "--strip",
      "--no-keep-llvm",
      "--print",
      "diagnostics",
      "-o",
      binary,
    ],
    {
      env: {
        ...process.env,
        HOME: dir,
        SCRIPTC_CHECKER_SERVER: "0",
        SCRIPTC_CODEGEN_SERVER: "0",
      },
    },
  );
  if (check) {
    const reuse = process.argv[3] === "--orch";
    const orch = reuse ? process.argv[4] : dir + "/orch";
    assert.ok(orch !== undefined && orch !== "", "--orch requires a native executable path");
    const args = process.argv.slice(reuse ? 5 : 3);
    process.stdout.write(
      run(process.execPath, [...args, "tooling/daemon-client-native.process.test.ts", binary], {
        env,
      }),
    );
    if (!reuse) run(process.execPath, ["tooling/native-build.ts", "native", orch], { env });
    process.stdout.write(
      run(process.execPath, [...args, "tooling/native-rpc.process.test.ts", orch], { env }),
    );
    if (process.platform === "darwin") await benchmark();
  } else {
    console.log(
      JSON.stringify({
        binary_bytes: statSync(binary).size,
        build_ms: Number(process.hrtime.bigint() - start) / 1e6,
      }),
    );
    await benchmark();
  }
} finally {
  rmSync(dir, { recursive: true, force: true });
}
