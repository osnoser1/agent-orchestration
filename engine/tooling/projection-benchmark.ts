import { Buffer } from "node:buffer";
import { execFileSync } from "node:child_process";
import { closeSync, fsyncSync, mkdtempSync, openSync, rmSync, statSync, writeSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

import type { Source } from "../src/projection/fold.ts";
import { openProjection } from "../src/projection/sqlite.ts";
import { refresh } from "./projection-queries.ts";

function sample(operation: () => void) {
  const times: number[] = [];
  for (let round = -3; round < 31; round++) {
    const start = performance.now();
    operation();
    if (round >= 0) times.push(performance.now() - start);
  }
  times.sort((a, b) => a - b);
  return { median: Number(times[15]), p95: Number(times[29]) };
}

type Fixture = { repos: number; split: boolean; rotated: boolean };

function sources(size: number, fixture: Fixture) {
  const result: Source[] = [];
  for (const stream of ["decision", "usage"] as const) {
    if (stream === "usage" && !fixture.split) continue;
    const chunks: Buffer[] = [];
    for (let start = 0; start < size; start += 100000) {
      const rows: string[] = [];
      for (let i = start; i < Math.min(size, start + 100000); i++) {
        if (stream === "decision")
          rows.push(
            JSON.stringify({ ref: "r" + i, repo: "p" + (i % fixture.repos), event: "select" }),
          );
        if (stream === "usage" || !fixture.split)
          rows.push(JSON.stringify({ event: "usage", run_key: "k" + i }));
      }
      chunks.push(Buffer.from(rows.join("\n") + "\n"));
      if (!fixture.rotated && start + 100000 < size) continue;
      const id = result.length + 1;
      result.push({
        id,
        stream,
        path: String(id),
        dev: "1",
        ino: String(id),
        stamp: "1",
        bytes: Buffer.concat(chunks),
      });
      chunks.length = 0;
    }
  }
  return result;
}

function calibrate(root: string) {
  const floor = sample(() => execFileSync("python3", ["-S", "-c", "pass"]));
  const fd = openSync(join(root, "sync"), "w");
  const sync = sample(() => {
    writeSync(fd, "x");
    fsyncSync(fd);
  });
  closeSync(fd);
  return { floor, sync };
}

function benchmark(
  root: string,
  size: number,
  fixture: Fixture,
  { floor, sync }: ReturnType<typeof calibrate>,
) {
  const path = join(root, fixture.repos + ".sqlite");
  const openStart = performance.now();
  const db = openProjection(path);
  const openMs = performance.now() - openStart;
  try {
    const snapshot = {
      ledger: "bench",
      generation: "1",
      revision: "1",
      boot: { kind: "test", value: "1" },
      order: null,
      sources: sources(size, fixture),
    };
    const start = performance.now();
    const index = refresh(db, snapshot);
    const buildMs = performance.now() - start;
    let seed = 601;
    function random(max: number) {
      seed = (Math.imul(seed, 1664525) + 1013904223) >>> 0;
      return Math.floor((seed / 4294967296) * max);
    }
    const point = sample(() => {
      const id = [0, Math.floor(size / 2), size - 1, size][random(4)] ?? size;
      if (index.queryRef("r" + id).rows.length !== (id === size ? 0 : 1))
        throw new Error("Incorrect point");
    });
    const batch = sample(() => {
      const ids = Array.from({ length: 50 }, () => random(size + Math.floor(size / 4)));
      const result = index.usageKeys(ids.map((id) => "k" + id));
      if (
        result.total !== size ||
        result.recorded.length !== new Set(ids.filter((id) => id < size)).size
      )
        throw new Error("Incorrect batch");
    });
    db.exec("PRAGMA wal_checkpoint(TRUNCATE)");
    const normalized = [point.p95, batch.p95].map((ms) => (ms * 5.11) / floor.median);
    console.log(
      JSON.stringify({
        size,
        fixture,
        openMs,
        floor,
        sync,
        buildMs,
        point,
        batch,
        normalized,
        bytes: statSync(path).size,
        rss: process.memoryUsage().rss,
      }),
    );
    if (Number(normalized[0]) > 1 || Number(normalized[1]) > 5) process.exitCode = 1;
  } finally {
    db.close();
  }
}

if (import.meta.main) {
  const root = mkdtempSync(join(tmpdir(), "projection-bench-"));
  try {
    const calibration = calibrate(root);
    const full = process.argv.includes("--full");
    for (const fixture of [
      { repos: 100, split: true, rotated: true },
      { repos: 3, split: false, rotated: false },
      { repos: 30, split: true, rotated: false },
      { repos: 300, split: false, rotated: true },
    ]) {
      benchmark(root, full ? 2000000 : 10000, fixture, calibration);
    }
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
}
