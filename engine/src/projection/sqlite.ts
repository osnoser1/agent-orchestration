import { createHash } from "node:crypto";
import { DatabaseSync } from "node:sqlite";

export function sqliteCode(error: unknown): number | undefined {
  if (typeof error !== "object" || error === null || !("errcode" in error)) return undefined;
  const code = error.errcode;
  return typeof code === "number" && Number.isSafeInteger(code) ? code & 255 : undefined;
}

export function digest(key: string): Buffer {
  return createHash("blake2b512").update(key).digest().subarray(0, 12);
}

export function count(value: unknown): number {
  if (typeof value !== "number" || !Number.isSafeInteger(value) || value < 0)
    throw new RangeError("Unsafe projection count");
  return value;
}

export function openProjection(path: string): DatabaseSync {
  const db = new DatabaseSync(path);
  try {
    db.exec("PRAGMA busy_timeout=1000");
    const version = String(db.prepare("SELECT sqlite_version() AS version").get()?.version);
    const [major, minor, patch] = version.split(".").map(Number);
    if (count(major) * 1000000 + count(minor) * 1000 + count(patch) < 3051003)
      throw new Error("SQLite 3.51.3 required");
    db.exec("PRAGMA synchronous=OFF; PRAGMA journal_mode=WAL; PRAGMA busy_timeout=0");
    if (
      db.prepare("PRAGMA journal_mode").get()?.journal_mode !== "wal" ||
      db.prepare("PRAGMA synchronous").get()?.synchronous !== 0
    )
      throw new Error("Projection requires WAL and synchronous=OFF");
    return db;
  } catch (error) {
    db.close();
    throw error;
  }
}
