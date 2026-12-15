import { Buffer } from "node:buffer";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import type { DatabaseSync } from "node:sqlite";

import { cleanRef } from "../src/projection/clean-ref.ts";
import { isEntry, points, ScannerRequired, type Source } from "../src/projection/fold.ts";
import { frames, assemble } from "../src/projection/frames.ts";
import { digest, openProjection, sqliteCode } from "../src/projection/sqlite.ts";
import { refresh } from "./projection-queries.ts";

type Input = {
  sources: { stream: Source["stream"]; data: string }[];
  refs: (string | null)[];
  raw: string;
  role: string;
  repo: string;
  keys: string[];
  identities: string[];
  collision: boolean;
  hasOrderFile?: boolean;
};

function strings(value: unknown): value is string[] {
  return Array.isArray(value) && value.every((item: unknown) => typeof item === "string");
}

function isSource(value: unknown): value is Input["sources"][number] {
  return (
    isEntry(value) &&
    Object.keys(value).length === 2 &&
    (value.stream === "decision" || value.stream === "usage") &&
    typeof value.data === "string"
  );
}

function request(value: unknown): value is Input {
  return (
    isEntry(value) &&
    Object.keys(value).length === (value.hasOrderFile === undefined ? 8 : 9) &&
    (value.hasOrderFile === undefined || typeof value.hasOrderFile === "boolean") &&
    Array.isArray(value.sources) &&
    value.sources.every(isSource) &&
    Array.isArray(value.refs) &&
    value.refs.every((key: unknown) => key === null || typeof key === "string") &&
    strings(value.identities) &&
    strings(value.keys) &&
    typeof value.raw === "string" &&
    typeof value.role === "string" &&
    typeof value.repo === "string" &&
    typeof value.collision === "boolean"
  );
}

function plans(db: DatabaseSync) {
  for (const [name, sql] of Object.entries(points)) {
    const details = db
      .prepare("EXPLAIN QUERY PLAN " + sql)
      .all()
      .map((row) => String(row.detail));
    if (
      !details.some((detail) => detail.includes("SEARCH ")) ||
      details.some((detail) => detail.includes("SCAN "))
    )
      throw new Error("Unindexed " + name);
  }
}

function probe(db: DatabaseSync, path: string) {
  const bytes = Buffer.from("雪".repeat(6000));
  if (!assemble("probe", frames("probe", bytes)).equals(bytes))
    throw new Error("Invalid frame round trip");
  const other = openProjection(path);
  db.exec("BEGIN IMMEDIATE");
  try {
    let code;
    try {
      other.exec("BEGIN IMMEDIATE");
    } catch (error) {
      code = sqliteCode(error);
    }
    if (code !== 5 || sqliteCode({ errcode: 262 }) !== 6)
      throw new Error("Expected numeric contention");
    if (digest("abc").toString("hex") !== "ba80a53f981c4d0d6a2797b6")
      throw new Error("Invalid digest");
    return db.prepare("SELECT sqlite_version() AS version").get()?.version;
  } finally {
    db.exec("ROLLBACK");
    other.close();
  }
}

function project(db: DatabaseSync, input: Input) {
  const sources = input.sources.map((source, i) => ({
    id: input.sources.length - i,
    path: String(i),
    stream: source.stream,
    dev: "9007199254740993",
    ino: "18446744073709551614",
    stamp: "1",
    bytes: Buffer.from(source.data, "base64"),
  }));
  const index = refresh(
    db,
    {
      ledger: "fixture",
      generation: "g",
      revision: "r",
      boot: { kind: "test", value: "1" },
      order:
        input.hasOrderFile === true
          ? { mode: null, identity: "order", offset: 0, anchor: "" }
          : null,
      sources,
    },
    input.collision ? () => digest("collision") : digest,
  );
  plans(db);
  const identity = db.prepare("SELECT dev,ino FROM segments LIMIT 1").get();
  if (
    sources.length > 0 &&
    (identity?.dev !== "9007199254740993" || identity.ino !== "18446744073709551614")
  )
    throw new Error("Lost precision");
  const { raw, repo, role } = input;
  return {
    refs: input.refs.map((key) => index.queryRef(key).rows.map((row) => [row.position, row.entry])),
    attempts: index.attempt(raw, role, repo).rows.map((row) => row.entry),
    decisions: index.decisionCandidates({ kind: "raw", ref: raw }).rows.map((row) => row.entry),
    identities: input.identities.map((key) => index.hasIdentity(key).found),
    usage: index.usageKeys(input.keys, input.identities),
  };
}

function run(input: Input) {
  const root = mkdtempSync(join(tmpdir(), "projection-"));
  try {
    const path = join(root, "db");
    const db = openProjection(path);
    try {
      const version = probe(db, path);
      return { version, backend: "sqlite", ...project(db, input) };
    } catch (error) {
      if (error instanceof ScannerRequired) return { backend: "scanner", reason: error.message };
      throw error;
    } finally {
      db.close();
    }
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
}

function longRefs() {
  const size = 1024 * 1024;
  const cases = [
    ["a" + "-".repeat(size) + "b", "a" + "-".repeat(63)],
    ["a" + " ".repeat(size) + "b", "a-b"],
    ["/a" + "/".repeat(size) + "b", "b"],
    ["/a" + "\\".repeat(size) + "b", "a-b"],
  ] as const;
  return cases.map(([ref, expected]) => {
    const start = performance.now();
    const result = cleanRef(ref);
    const elapsed = performance.now() - start;
    if (result !== expected) throw new Error("Incorrect long reference");
    return elapsed;
  });
}

if (process.argv.includes("--long-refs")) {
  console.log(JSON.stringify(longRefs()));
} else {
  const input: unknown = JSON.parse(readFileSync(0, "utf8"));
  if (!request(input)) throw new Error("Invalid fixture request");
  console.log(JSON.stringify(run(input)));
}
