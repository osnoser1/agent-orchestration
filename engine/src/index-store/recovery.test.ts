import assert from "node:assert/strict";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { test } from "node:test";

import { openProjection } from "../projection/sqlite.ts";
import { boot } from "./boot.ts";
import { revision } from "./cursor.ts";
import { needsBuild } from "./generation.ts";
import { busy, deadline, locked, retry, transaction } from "./locks.ts";
import { manifest } from "./wire.ts";

void test("boot identity separates sysctl variants and fails closed", () => {
  const id = "12345678-1234-1234-1234-123456789abc";
  assert.deepEqual(
    boot("linux", () => id),
    { kind: "linux", value: id },
  );
  assert.deepEqual(
    boot("darwin", () => id),
    { kind: "kern.bootsessionuuid", value: id },
  );
  assert.deepEqual(
    boot("darwin", (key) => (key === "kern.boottime" ? "{ sec = 123, usec = 456 } date" : "")),
    { kind: "kern.boottime", value: "123.000456" },
  );
  for (const value of [
    "",
    "text",
    id + "\n",
    "{ sec = 0, usec = 0 }",
    "{ sec = 1, usec = 1000000 }",
  ])
    assert.equal(
      boot("darwin", () => value),
      null,
    );
  assert.equal(
    boot("win32", () => id),
    null,
  );
});
void test("only numeric corruption codes justify replacement", () => {
  for (const code of [5, 6, 11, 26, 10, 13, 8, 42]) {
    for (const extension of [0, 256, 512]) {
      const error = { errcode: code + extension };
      assert.equal(busy(error), [5, 6].includes(code));
      assert.equal(needsBuild(error), [11, 26].includes(code));
    }
  }
  assert.equal(needsBuild({ errcode: "11" }), false);
  let tries = 0;
  assert.equal(
    retry(deadline({ timeout: 5000, min: 50, max: 500 }), () => {
      if (++tries < 3) throw Object.assign(new Error("busy"), { errcode: 261 });
      return tries;
    }),
    3,
  );
});
void test("rolled back writes cannot mask the original failure", (t) => {
  const root = mkdtempSync(tmpdir() + "/recovery-");
  const db = openProjection(root + "/test");
  t.after(() => {
    db.close();
    rmSync(root, { recursive: true, force: true });
  });
  db.exec("CREATE TABLE facts(k INTEGER PRIMARY KEY)");
  for (const rollback of [false, true]) {
    const failure = new Error("original");
    assert.throws(
      () =>
        transaction(db, deadline({ timeout: 5000, min: 50, max: 500 }), () => {
          db.exec("INSERT INTO facts VALUES(1)");
          if (rollback) db.exec("ROLLBACK");
          throw failure;
        }),
      (err) => err === failure,
    );
    assert.equal(db.prepare("SELECT * FROM facts").get(), undefined);
  }
});
void test("manifest accepts only canonical suffixes", () => {
  const file = { suffix: "", dev: "1", ino: "9007199254740993", stamp: "1:2", size: 1 };
  assert.deepEqual(manifest([file]), [file]);
  assert.throws(() => manifest([file, file]));
  assert.throws(() => manifest([{ ...file, other: 1 }]));
  for (const suffix of ["../x", "/a", ".usage.jsonl.lock", ".archive-1", ".order\n"])
    assert.throws(() => manifest([{ ...file, suffix }]));
});

void test("admission timeout does not diagnose lock damage", () => {
  assert.throws(() => locked("unused", { timeout: 5000, min: 50, max: 500, end: 0 }, () => true), {
    message: "Index timeout",
  });
});
void test("revision is independent of object keys and stream interleaving", () => {
  const file = { suffix: "", dev: "1", ino: "2", size: 3, stamp: "4:5" };
  const usage = { ...file, suffix: ".usage.jsonl" };
  const order = { ...file, suffix: ".order" };
  const archive = { ...file, suffix: ".archive-0000000000000001" };
  const mixed = [order, archive, usage, { stamp: "4:5", size: 3, dev: "1", suffix: "", ino: "2" }];
  const ordered = [archive, file, usage, order];
  assert.equal(JSON.stringify(manifest(mixed)), JSON.stringify(ordered));
  assert.equal(revision(mixed), revision(ordered));
  assert.notEqual(revision([file, archive, usage, order]), revision(ordered));
});
