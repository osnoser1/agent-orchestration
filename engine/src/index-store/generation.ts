import { existsSync, lstatSync } from "node:fs";
import type { DatabaseSync } from "node:sqlite";

import { ScannerRequired } from "../projection/fold.ts";
import { schema } from "../projection/schema.ts";
import { count, sqliteCode } from "../projection/sqlite.ts";
import type { Boot } from "./boot.ts";
import {
  anchor,
  read,
  reconcile,
  Rebuild,
  revision,
  verify,
  type Stats,
  type Manifest,
} from "./cursor.ts";
import { open, retry, transaction, type Deadline } from "./locks.ts";

export class SnapshotChanged extends Error {}
export type Session = {
  ledger: string;
  path: string;
  generation: string;
  boot: Boot;
  limit: Deadline;
  phase: (name: string) => void;
};
export function needsBuild(error: unknown): boolean {
  const code = sqliteCode(error);
  return code === 11 || code === 26 || error instanceof Rebuild;
}
function orderState(db: DatabaseSync, s: Session, files: Manifest, initial: boolean) {
  const file = files.find((f) => f.suffix === ".order");
  const identity = file ? file.dev + ":" + file.ino + ":" + file.stamp : null;
  const mode = file && file.size > 0 ? read(s.ledger, file, file.size - 1, 1).toString() : null;
  if (mode !== null && mode !== "S" && mode !== "M") throw new ScannerRequired("Invalid order");
  if (!initial) checkMeta(db, s, file, identity);
  return {
    identity,
    mode,
    offset: file?.size ?? 0,
    hash: file ? anchor(s.ledger, file, file.size) : null,
  };
}
function validateRevision(db: DatabaseSync, s: Session, meta: Record<string, unknown>) {
  const previous: Manifest = [];
  let total = 0;
  for (const row of db.prepare("SELECT * FROM segments ORDER BY stream,ordinal").all()) {
    const path = String(row.path);
    if (!path.startsWith(s.ledger)) throw new Rebuild();
    previous.push({
      suffix: path.slice(s.ledger.length),
      dev: String(row.dev),
      ino: String(row.ino),
      size: count(row.offset),
      stamp: String(row.source_stamp),
    });
    total = count(total + count(row.usage_count));
  }
  if (meta.order_identity !== null) {
    if (typeof meta.order_identity !== "string") throw new Rebuild();
    const [dev, ino, ...stamp] = meta.order_identity.split(":");
    if (dev === undefined || ino === undefined) throw new Rebuild();
    previous.push({
      suffix: ".order",
      dev,
      ino,
      size: count(meta.order_offset),
      stamp: stamp.join(":"),
    });
  }
  if (meta.revision !== revision(previous) || total !== meta.usage_count) throw new Rebuild();
}
function checkMeta(
  db: DatabaseSync,
  s: Session,
  file: Manifest[number] | undefined,
  identity: string | null,
) {
  const meta = db.prepare("SELECT * FROM meta WHERE singleton=1").get();
  if (
    !meta ||
    meta.schema !== 1 ||
    meta.ledger !== s.ledger ||
    meta.generation !== s.generation ||
    meta.boot_kind !== s.boot.kind ||
    meta.boot_value !== s.boot.value
  )
    throw new Rebuild();
  validateRevision(db, s, meta);
  if (meta.order_identity !== null) {
    if (
      !file ||
      !String(meta.order_identity).startsWith(file.dev + ":" + file.ino + ":") ||
      (file.size === meta.order_offset && identity !== meta.order_identity) ||
      file.size < count(meta.order_offset) ||
      anchor(s.ledger, file, count(meta.order_offset)) !== meta.order_anchor
    )
      throw new Rebuild();
  }
}
export function update(
  db: DatabaseSync,
  s: Session,
  files: Manifest,
  phase: "build" | "prepare" | "finish" | "validate" = "prepare",
): Stats {
  const initial = phase === "build";
  let stats = { rows: 0, bytes: 0, total: 0 };
  transaction(
    db,
    s.limit,
    () => {
      if (initial) db.exec(schema);
      let order: ReturnType<typeof orderState>;
      try {
        order = orderState(db, s, files, initial);
        stats = reconcile(db, s.ledger, files, initial);
      } catch (error) {
        if (phase === "validate" && error instanceof Rebuild)
          throw new SnapshotChanged("Source changed during build");
        throw error;
      }
      s.phase(phase === "prepare" ? "replay" : initial ? "staged" : phase);
      for (const file of files) verify(s.ledger, file);
      db.prepare("INSERT OR REPLACE INTO meta VALUES(1,1,?,?,?,?,?,?,?,?,?,?)").run(
        s.ledger,
        s.boot.kind,
        s.boot.value,
        s.generation,
        order.mode,
        order.identity,
        order.offset,
        order.hash,
        stats.total,
        revision(files),
      );
    },
    () => s.phase("commit"),
  );
  s.phase(initial ? "built" : "committed");
  return stats;
}
export function database<T>(s: Session, initial: boolean, operation: (db: DatabaseSync) => T): T {
  if (!initial && !existsSync(s.path)) throw new Rebuild();
  if (
    initial &&
    ["", "-wal", "-shm", "-journal"].some(
      (suffix) => lstatSync(s.path + suffix, { throwIfNoEntry: false }) !== undefined,
    )
  )
    throw new Rebuild();
  const db = retry(s.limit, () => {
    s.phase("setup");
    return open(s.path);
  });
  try {
    return operation(db);
  } finally {
    db.close();
  }
}
export function build(s: Session, files: Manifest): void {
  database(s, true, (db) => {
    const result = update(db, s, files, "build");
    s.phase("checkpoint");
    retry(s.limit, () => {
      const checkpoint = db.prepare("PRAGMA wal_checkpoint(TRUNCATE)").get();
      if (checkpoint?.busy !== 0) throw Object.assign(new Error("Checkpoint busy"), { errcode: 5 });
    });
    const checks = retry(s.limit, () => {
      s.phase("integrity");
      return db.prepare("PRAGMA integrity_check").all();
    });
    if (checks.length !== 1 || checks[0]?.integrity_check !== "ok") throw new Rebuild();
    const sums = db
      .prepare(
        "SELECT coalesce(sum(physical_lines),0) AS rows, coalesce(sum(usage_count),0) AS total,coalesce(sum(offset),0) AS bytes FROM segments",
      )
      .get();
    if (result.rows !== sums?.rows || result.total !== sums.total || result.bytes !== sums.bytes)
      throw new Rebuild();
  });
  s.phase("closed");
}
