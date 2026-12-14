import { lstatSync } from "node:fs";
import type { DatabaseSync } from "node:sqlite";

import { sqliteCode, openProjection } from "../projection/sqlite.ts";

export type Settings = { timeout: number; min: number; max: number };
export type Deadline = Settings & { end: number };
export function deadline(settings: Settings): Deadline {
  if (
    ![settings.timeout, settings.min, settings.max].every(
      (n) => Number.isSafeInteger(n) && n > 0,
    ) ||
    settings.min > settings.max
  )
    throw new Error("Invalid index settings");
  return { ...settings, end: performance.now() + settings.timeout };
}
export function busy(error: unknown): boolean {
  const code = sqliteCode(error);
  return code === 5 || code === 6;
}
class IndexTimeout extends Error {}
const sleeper = new Int32Array(new SharedArrayBuffer(4));
export function retry<T>(limit: Deadline, operation: () => T): T {
  for (;;) {
    if (performance.now() >= limit.end) throw new IndexTimeout("Index timeout");
    try {
      return operation();
    } catch (error) {
      const remaining = limit.end - performance.now();
      if (!busy(error) || remaining <= 0) throw error;
      const jitter = limit.min + Math.random() * (limit.max - limit.min);
      Atomics.wait(sleeper, 0, 0, Math.min(jitter / 1000, remaining));
    }
  }
}
export function privateFile(path: string): void {
  const s = lstatSync(path);
  if (!s.isFile() || s.nlink !== 1 || (s.mode & 0o077) !== 0 || s.uid !== process.getuid?.())
    throw new Error("Unsafe cache entry");
}
export function open(path: string): DatabaseSync {
  for (const suffix of ["", "-journal", "-shm", "-wal"])
    if (lstatSync(path + suffix, { throwIfNoEntry: false }) !== undefined)
      privateFile(path + suffix);
  return openProjection(path);
}
export function transaction(
  db: DatabaseSync,
  limit: Deadline,
  write: () => void,
  beforeCommit?: () => void,
): void {
  retry(limit, () => db.exec("BEGIN IMMEDIATE"));
  try {
    write();
    retry(limit, () => {
      beforeCommit?.();
      db.exec("COMMIT");
    });
  } catch (error) {
    if (db.isTransaction) {
      try {
        db.exec("ROLLBACK");
      } catch {
        throw error;
      }
    }
    throw error;
  }
}
function acquire(path: string, limit: Deadline, election: boolean) {
  const db = open(path);
  try {
    const begin = () => db.exec("BEGIN IMMEDIATE");
    if (election) begin();
    else retry(limit, begin);
    const version = db.prepare("PRAGMA user_version").get()?.user_version;
    if (version === 0 && !db.prepare("SELECT 1 FROM sqlite_schema LIMIT 1").get()) {
      db.exec(
        "CREATE TABLE guard(id INTEGER PRIMARY KEY CHECK(id=1)); INSERT OR IGNORE INTO guard VALUES(1); PRAGMA user_version=1; COMMIT",
      );
      if (election) begin();
      else retry(limit, begin);
    } else if (version !== 1) throw new Error("Invalid permanent lock schema");
    const rows = db.prepare("SELECT id FROM guard").all();
    if (rows.length !== 1 || rows[0]?.id !== 1) throw new Error("Invalid permanent lock");
    return db;
  } catch (error) {
    db.close();
    throw error;
  }
}
export function locked<T>(path: string, limit: Deadline, operation: () => T, election = false): T {
  let db: DatabaseSync;
  try {
    db = election ? acquire(path, limit, true) : retry(limit, () => acquire(path, limit, false));
  } catch (error) {
    if (busy(error) || error instanceof IndexTimeout) throw error;
    throw new Error(
      "Cannot acquire " + path.slice(path.lastIndexOf("/") + 1) + ". Check permanent lock database",
    );
  }
  try {
    return operation();
  } finally {
    db.close();
  }
}
export function streams<T>(ledger: string, limit: Deadline, operation: () => T): T {
  return locked(ledger + ".lock.sqlite", limit, () =>
    locked(ledger + ".usage.lock.sqlite", limit, operation),
  );
}
