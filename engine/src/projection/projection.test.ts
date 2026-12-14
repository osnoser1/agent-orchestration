import assert from "node:assert/strict";
import { Buffer } from "node:buffer";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test, type TestContext } from "node:test";

import { cleanRef, ScannerRequired, type Snapshot } from "./fold.ts";
import { assemble, frames } from "./frames.ts";
import { points, refresh } from "./queries.ts";
import { count, digest, openProjection, sqliteCode } from "./sqlite.ts";

function database(t: TestContext) {
  const root = mkdtempSync(join(tmpdir(), "projection-test-"));
  const db = openProjection(join(root, "db"));
  t.after(() => {
    db.close();
    rmSync(root, { recursive: true, force: true });
  });
  return db;
}

function fixture(bytes: string, revision = "1"): Snapshot {
  return {
    ledger: "ledger",
    boot: { kind: "test", value: "boot" },
    generation: "g",
    revision,
    order: { mode: "M", identity: "order", offset: 3, anchor: "abc" },
    sources: [
      {
        id: 51,
        stream: "decision",
        path: "active",
        dev: "1",
        ino: "18446744073709551615",
        stamp: "2",
        bytes: Buffer.from(bytes),
      },
    ],
  };
}

void test("point plans use searches without scans", (t) => {
  const db = database(t);
  refresh(db, fixture("{}"));
  for (const sql of Object.values(points)) {
    const plan = db
      .prepare("EXPLAIN QUERY PLAN " + sql)
      .all()
      .map((row) => String(row.detail))
      .join(" ");
    assert.ok(plan.includes("SEARCH "), plan);
    assert.ok(!plan.includes("SCAN "), plan);
  }
});

void test("versioned refresh rolls back unsupported snapshots and invalidates old handles", (t) => {
  const db = database(t);
  const snapshot = fixture(
    '{"ref":"old","idempotency_key":"old"}\n{"event":"usage","run_key":"old"}',
  );
  const first = refresh(db, snapshot);
  const bad = fixture('{"ref":"new"}\n{"total":9007199254740993}', "2");
  assert.throws(() => refresh(db, bad), ScannerRequired);
  const legacy = fixture('{"event":"select"}', "2");
  for (const source of legacy.sources) source.stream = "usage";
  assert.throws(() => refresh(db, legacy), ScannerRequired);
  assert.equal(first.queryRef("old").rows.length, 1);
  const next = refresh(db, fixture('{"ref":"new"}', "2"));
  assert.throws(() => first.queryRef("old"), ScannerRequired);
  assert.equal(next.queryRef("old").rows.length, 0);
  assert.equal(next.hasIdentity("old").found, false);
  assert.equal(next.usageKeys(["old"]).total, 0);
  assert.equal(db.prepare("PRAGMA integrity_check").get()?.integrity_check, "ok");
});

void test("rebuild preserves the original SQLite error after an automatic rollback", (t) => {
  const db = database(t);
  const previous = refresh(db, fixture('{"ref":"old"}'));
  db.exec(
    "CREATE TRIGGER fail_insert BEFORE INSERT ON decisions BEGIN SELECT RAISE(ROLLBACK, 'rebuild interrupted'); END",
  );
  assert.throws(() => refresh(db, fixture('{"ref":"new"}', "2")), {
    errcode: 1811,
    message: "rebuild interrupted",
  });
  assert.equal(previous.queryRef("old").rows.length, 1);
});

void test("unsupported object keys require the scanner at every nesting level", (t) => {
  const db = database(t);
  for (const key of ["\ud800", "a\0b"]) {
    for (const row of [{ [key]: 1 }, { nested: [{ [key]: 1 }] }]) {
      assert.throws(() => refresh(db, fixture(JSON.stringify(row))), ScannerRequired);
    }
  }
});

void test("preserves canonical byte ranges, physical positions and raw JSON across line endings", (t) => {
  const db = database(t);
  const prefix = '{"ref":"☃"}\r\n\rbroken\n';
  const payload = '{ "_ledger_order":3, "ref":"r", "event":"pick", "repo":"p", "trace_id":"t" }';
  const snapshot = fixture(prefix + payload);
  const index = refresh(db, snapshot);
  for (const source of snapshot.sources) source.bytes.fill(0);
  const row = index.queryRef("r").rows[0];
  assert.equal(row?.position, 3);
  assert.equal(row.start, Buffer.byteLength(prefix));
  assert.deepEqual(row.bytes, Buffer.from(payload));
  row.bytes.fill(0);
  assert.equal(index.queryRef("r").rows[0]?.bytes.toString(), payload);
  assert.equal(row.entry._ledger_order, undefined);
  assert.equal(db.prepare("SELECT payload FROM decisions WHERE line=3").get()?.payload, payload);
  assert.equal(db.prepare("SELECT physical_lines FROM segments").get()?.physical_lines, 4);
  const candidate = index.decisionCandidates({ kind: "repo", repo: "p", ref: "r" }).rows[0];
  assert.deepEqual(candidate?.entry, row.entry);
  assert.equal(candidate.bytes.toString(), payload);
  assert.equal(index.decisionCandidates({ kind: "trace", trace: "t" }).rows.length, 1);
  assert.equal(index.decisionCandidates({ kind: "event", event: "pick" }).rows.length, 1);
  assert.throws(
    () => index.decisionCandidates({ kind: "event", event: "quota-sample" }),
    ScannerRequired,
  );
});

void test("usage collisions and duplicates retain positions without telemetry payloads", (t) => {
  const db = database(t);
  const usage = '{"event":"usage","run_key":"one","idempotency_key":"key"}\n';
  const snapshot = fixture(usage + usage + '{"event":"quota-sample","run_key":"two"}');
  const index = refresh(db, snapshot, () => digest("forced"));
  assert.deepEqual(index.usageKeys(["two", "one", "one"], ["key"]), {
    generation: "g",
    revision: "1",
    recorded: ["one"],
    total: 2,
    identities: ["key"],
  });
  assert.equal(db.prepare("SELECT count(*) AS n FROM identities").get()?.n, 2);
  assert.equal(db.prepare("SELECT count(*) AS n FROM decisions").get()?.n, 0);
  assert.equal(db.prepare("SELECT count(*) AS n FROM usage_run_keys").get()?.n, 2);
  db.exec("UPDATE usage_run_keys SET byte_len=99999");
  assert.throws(() => index.usageKeys(["one"]), ScannerRequired);
});

void test("legacy keys retain Python whitespace, path and punctuation rules", () => {
  assert.equal(cleanRef(" \u001c\u0085"), null);
  assert.equal(cleanRef("\u001c./dir/name! /"), "name");
  assert.equal(cleanRef("C:\\dir\\name"), "C:-dir-name");
  assert.equal(cleanRef("~repo/!!!"), "item");
  assert.equal(cleanRef("a".repeat(63) + " ! b"), "a".repeat(63) + "-");
  assert.equal(cleanRef("a:#._---b"), "a:#._---b");
  assert.equal(cleanRef("--a--b--"), "a--b");
  assert.equal(cleanRef("PR #123 - fix"), "PR-#123---fix");
  assert.equal(cleanRef("a".repeat(62) + "--b"), "a".repeat(62) + "--");
  assert.equal(cleanRef("a".repeat(62) + "---"), "a".repeat(62));
});

void test("numeric errors, digest truncation and unsafe offsets", () => {
  assert.equal(digest("abc").toString("hex"), "ba80a53f981c4d0d6a2797b6");
  assert.equal(sqliteCode({ errcode: 517 }), 5);
  assert.equal(sqliteCode({ errcode: 267 }), 11);
  assert.equal(sqliteCode({ errcode: "5" }), undefined);
  for (const value of [-1, 1.5, Number.MAX_SAFE_INTEGER + 1])
    assert.throws(() => count(value), RangeError);
});

void test("bounded frames round-trip split UTF-8 and reject invalid envelopes", () => {
  const bytes = Buffer.from("🎯a".repeat(10000));
  const lines = frames("雪", bytes);
  assert.ok(lines.every((line) => Buffer.byteLength(line) + 1 <= 16384));
  assert.deepEqual(assemble("雪", lines), bytes);
  assert.deepEqual(assemble("empty", frames("empty", Buffer.alloc(0))), Buffer.alloc(0));
  for (const bad of [
    [],
    lines.slice(1),
    lines.slice(0, -1),
    lines.toReversed(),
    lines.map((line) => line.replace('"data":"', '"data":"AAAA')),
    [...lines, ...lines],
    lines.map((line) => line.replace("{", '{"extra":0,')),
  ])
    assert.throws(() => assemble("雪", bad));
  assert.throws(() => assemble("other", lines));
  assert.throws(() => frames("雪".repeat(6000), bytes));
});
