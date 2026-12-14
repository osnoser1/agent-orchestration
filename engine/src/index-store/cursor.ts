import { createHash } from "node:crypto";
import { closeSync, fstatSync, openSync, readSync, lstatSync } from "node:fs";
import type { DatabaseSync } from "node:sqlite";

import { ScannerRequired, indexLine, inserts, type Source } from "../projection/fold.ts";
import { count, digest } from "../projection/sqlite.ts";

export type Stats = { rows: number; bytes: number; total: number };
export class Rebuild extends Error {}
export type FileStamp = { suffix: string; dev: string; ino: string; size: number; stamp: string };
export type Manifest = FileStamp[];
function streamRank(suffix: string) {
  return suffix === ".order" ? 2 : suffix.startsWith(".usage.jsonl") ? 1 : 0;
}
export function canonical(files: Manifest): Manifest {
  return files
    .map(({ suffix, dev, ino, size, stamp }) => ({ suffix, dev, ino, size, stamp }))
    .sort((a, b) => streamRank(a.suffix) - streamRank(b.suffix));
}
export function revision(files: Manifest): string {
  return createHash("sha256")
    .update(JSON.stringify(canonical(files)))
    .digest("hex");
}
export function verify(ledger: string, file: FileStamp, fd?: number): void {
  const s =
    fd === undefined
      ? lstatSync(ledger + file.suffix, { bigint: true })
      : fstatSync(fd, { bigint: true });
  if (
    !s.isFile() ||
    s.nlink !== 1n ||
    String(s.dev) !== file.dev ||
    String(s.ino) !== file.ino ||
    s.size < BigInt(count(file.size)) ||
    (s.size === BigInt(file.size) && file.stamp !== String(s.mtimeNs) + ":" + String(s.ctimeNs))
  )
    throw new ScannerRequired("Source changed");
}
export function read(ledger: string, file: FileStamp, start: number, length: number): Buffer {
  if (count(start) + count(length) > file.size) throw new ScannerRequired("Invalid range");
  const fd = openSync(ledger + file.suffix, "r");
  try {
    verify(ledger, file, fd);
    const bytes = Buffer.alloc(length);
    if (length && readSync(fd, bytes, 0, length, start) !== length)
      throw new ScannerRequired("Short read");
    return bytes;
  } finally {
    closeSync(fd);
  }
}
export function anchor(ledger: string, file: FileStamp, end: number): string {
  if (!end) return "";
  const size = Math.min(4096, end);
  return createHash("sha256")
    .update(read(ledger, file, end - size, size))
    .digest("hex");
}
type Previous = Record<string, unknown>;
export function prefix(ledger: string, file: FileStamp, old: Previous): number {
  const offset = count(old.offset);
  if (file.size < offset || anchor(ledger, file, offset) !== old.anchor_hash) throw new Rebuild();
  if (
    file.size === offset &&
    old.source_stamp !== file.stamp &&
    (old.path === ledger + file.suffix ||
      String(old.source_stamp).split(":")[0] !== file.stamp.split(":")[0])
  )
    throw new Rebuild();
  return offset;
}
function chunk(ledger: string, file: FileStamp, start: number) {
  const bytes = read(ledger, file, start, Math.min(1024 * 1024, file.size - start));
  const end = bytes.lastIndexOf(10);
  if (end < 0) throw new ScannerRequired("Unterminated or oversized row");
  return bytes.subarray(0, end + 1);
}
function fold(sql: ReturnType<typeof inserts>, source: Source, offset: number, base: number) {
  let lines = 0,
    usage = 0,
    start = 0;
  const { bytes } = source;
  while (start < bytes.length) {
    let end = start;
    while (end < bytes.length && bytes[end] !== 10 && bytes[end] !== 13) end++;
    usage += indexLine(sql, source, { line: base + lines++, start, end, offset }, digest);
    start = end + (bytes[end] === 13 && bytes[end + 1] === 10 ? 2 : 1);
  }
  return { lines, usage };
}
export function reconcile(
  db: DatabaseSync,
  ledger: string,
  files: Manifest,
  initial: boolean,
): Stats {
  const old = db.prepare("SELECT * FROM segments").all();
  const previous = new Map(old.map((row) => [row.dev + ":" + String(row.ino), row]));
  let next = Math.max(0, ...old.map((row) => count(row.id))) + 1;
  const remaining = { decision: 65536, usage: 65536 };
  const ordinal = { decision: 0, usage: 0 };
  const sql = inserts(db);
  let total = 0,
    rows = 0,
    bytes = 0;
  db.exec("DELETE FROM segments");
  for (const file of files) {
    if (file.suffix === ".order") continue;
    const stream = file.suffix.startsWith(".usage.jsonl") ? "usage" : "decision";
    const key = file.dev + ":" + file.ino;
    const prior = previous.get(key);
    previous.delete(key);
    if (prior && prior.stream !== stream) throw new Rebuild();
    const id = prior ? count(prior.id) : next++;
    let offset = prior ? prefix(ledger, file, prior) : 0;
    const gap = file.size - offset;
    if (!initial && (remaining[stream] -= gap) < 0) throw new Rebuild();
    let lines = prior ? count(prior.physical_lines) : 0,
      usage = prior ? count(prior.usage_count) : 0;
    const path = ledger + file.suffix;
    while (offset < file.size) {
      const data = chunk(ledger, file, offset);
      const result = fold(sql, { ...file, path, id, stream, bytes: data }, offset, lines);
      offset += data.length;
      bytes += data.length;
      lines += result.lines;
      rows += result.lines;
      usage += result.usage;
    }
    sql.segment.run(
      id,
      stream,
      ordinal[stream]++,
      path,
      file.dev,
      file.ino,
      file.size,
      anchor(ledger, file, file.size),
      lines,
      file.stamp,
      usage,
    );
    total = count(total + usage);
  }
  if (previous.size) throw new Rebuild();
  return { total, rows, bytes };
}
