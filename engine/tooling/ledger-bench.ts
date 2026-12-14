import { execFileSync } from "node:child_process";
import { mkdtempSync, openSync, writeSync, fsyncSync, closeSync, rmSync } from "node:fs";
import { cpus, loadavg, tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
function summary(values: number[], factor = 1) {
  const sorted = values.toSorted((a, b) => a - b);
  if (sorted.length !== 31) throw new Error("Expected 31 rounds");
  return { median: Number(sorted[15]) * factor, p95: Number(sorted[29]) * factor };
}
function sample(op: () => void) {
  const times: number[] = [];
  for (let i = -3; i < 31; i++) {
    const start = performance.now();
    op();
    if (i >= 0) times.push(performance.now() - start);
  }
  return times;
}
const scratch = mkdtempSync(join(tmpdir(), "ledger-bench-"));
try {
  const floor = sample(() => execFileSync("python3", ["-S", "-c", "pass"]));
  const scale = 5.11 / summary(floor).median;
  const pair = (times: number[]) => ({ raw: summary(times), calibrated: summary(times, scale) });
  const fd = openSync(join(scratch, "sync"), "w");
  const sync = sample(() => {
    writeSync(fd, "x");
    fsyncSync(fd);
  });
  closeSync(fd);
  const version = (cmd: string, args = ["--version"]) =>
    execFileSync(cmd, args, { encoding: "utf8" }).trim();
  console.log(
    JSON.stringify({
      cpu: cpus()[0]?.model,
      load: loadavg(),
      node: process.version,
      python: version("python3"),
      scriptc: version("scriptc"),
      disk: version("df", ["-P", scratch]),
      floor: pair(floor),
      sync: pair(sync),
    }),
  );
  const output = execFileSync("python3", ["-m", "tests._projection_process"], {
    cwd: fileURLToPath(new URL("../..", import.meta.url)),
    encoding: "utf8",
  });
  const rounds = output
    .split("\n")
    .filter((line) => line.startsWith("{"))
    .map(
      (line) =>
        JSON.parse(line) as { sequential: number; burst: number; poisson: number; mixed: number },
    );
  const ratio = summary(rounds.map((r) => r.burst / r.sequential));
  console.log(
    JSON.stringify({
      T1w: pair(rounds.map((r) => r.sequential / 128)),
      burst: pair(rounds.map((r) => r.burst)),
      poisson: pair(rounds.map((r) => r.poisson)),
      mixed: pair(rounds.map((r) => r.mixed)),
      ratio,
    }),
  );
  if (ratio.p95 > 3) process.exitCode = 1;
} finally {
  rmSync(scratch, { recursive: true, force: true });
}
