import { Buffer, isUtf8 } from "node:buffer";
import { createHash } from "node:crypto";
import { basename } from "node:path";
import type { DatabaseSync, StatementSync } from "node:sqlite";

import { pythonRegex } from "../parity/regex.ts";
import { schema } from "./schema.ts";
import { count, digest } from "./sqlite.ts";

export type Source = {
  id: number;
  stream: "decision" | "usage";
  path: string;
  dev: string;
  ino: string;
  stamp: string;
  bytes: Buffer;
};
export type Snapshot = {
  ledger: string;
  generation: string;
  revision: string;
  boot: { kind: string; value: string };
  order: { mode: "S" | "M" | null; identity: string; offset: number; anchor: string } | null;
  sources: Source[];
};

export class ScannerRequired extends Error {}

const whitespace = pythonRegex("^\\s\\Z");
const pathPrefix = pythonRegex("^(?:[/~\\\\]|\\.\\.?/|[A-Za-z]:)");
const disallowed = pythonRegex("[^A-Za-z0-9._#:-]+");

function stripSpace(ref: string) {
  let start = 0;
  for (const char of ref) {
    if (!whitespace.test(char)) break;
    start += char.length;
  }
  let end = ref.length;
  while (end > start) {
    const last = ref.charCodeAt(end - 1);
    const previous = end - (last >= 0xdc00 && last <= 0xdfff ? 2 : 1);
    if (!whitespace.test(ref.slice(previous, end))) break;
    end = previous;
  }
  return ref.slice(start, end);
}

function pathLabel(label: string) {
  let end = label.length;
  while (end > 0 && (label.charCodeAt(end - 1) === 47 || label.charCodeAt(end - 1) === 92)) end--;
  return basename(label.slice(0, end));
}

export function cleanRef(ref: string | null): string | null {
  if (ref === null) return null;
  const label = stripSpace(ref);
  if (!label) return null;
  const key = (pathPrefix.test(label) ? pathLabel(label) : label).split(disallowed).join("-");
  let start = 0;
  let end = key.length;
  while (start < end && key.charCodeAt(start) === 45) start++;
  while (end > start && key.charCodeAt(end - 1) === 45) end--;
  return key.slice(start, Math.min(end, start + 64)) || "item";
}

export type Entry = Record<string, unknown>;
export function isEntry(value: unknown): value is Entry {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function validate(value: unknown): void {
  if (
    typeof value === "number" &&
    (!Number.isFinite(value) || (Number.isInteger(value) && !Number.isSafeInteger(value)))
  )
    throw new ScannerRequired("Unsafe JSON number");
  if (
    typeof value === "string" &&
    (value.includes("\0") || Buffer.from(value).toString() !== value)
  )
    throw new ScannerRequired("Unsupported string");
  if (typeof value === "object" && value !== null)
    for (const [key, child] of Object.entries(value)) {
      validate(key);
      validate(child);
    }
}

export function decode(payload: string): Entry | null {
  let value: unknown;
  try {
    value = JSON.parse(payload);
  } catch {
    if (payload.includes("NaN") || payload.includes("Infinity"))
      throw new ScannerRequired("Nonstandard JSON");
    return null;
  }
  if (!isEntry(value)) return null;
  validate(value);
  return value;
}

function text(value: unknown) {
  return typeof value === "string" ? value : null;
}

export function inserts(
  db: DatabaseSync,
): Record<"decision" | "usage" | "identity" | "segment", StatementSync> {
  return {
    decision: db.prepare("INSERT INTO decisions VALUES(?,?,?,?,?,?,?,?,?,?,?,?)"),
    usage: db.prepare("INSERT INTO usage_run_keys VALUES(?,?,?,?)"),
    identity: db.prepare("INSERT INTO identities VALUES(?,?,?)"),
    segment: db.prepare("INSERT INTO segments VALUES(?,?,?,?,?,?,?,?,?,?,?)"),
  };
}

export function indexLine(
  sql: ReturnType<typeof inserts>,
  source: Source,
  { line, start, end, offset = 0 }: { line: number; start: number; end: number; offset?: number },
  hash: typeof digest,
): number {
  const bytes = source.bytes.subarray(start, end);
  if (!isUtf8(bytes)) throw new ScannerRequired("Invalid UTF-8");
  const payload = bytes.toString("utf8");
  const row = decode(payload);
  if (!row) return 0;
  const id = source.id;
  const identity = text(row.idempotency_key);
  if (identity !== null) sql.identity.run(identity, id, offset + start);
  if (row.event === "usage") {
    const key = text(row.run_key);
    if (key !== null) sql.usage.run(hash(key), id, offset + start, end - start);
    return 1;
  }
  if (row.event === "quota-sample") return 0;
  if (source.stream === "usage") throw new ScannerRequired("Decision in usage stream");
  const ref = text(row.ref);
  const role = text(row.role);
  sql.decision.run(
    id,
    line,
    offset + start,
    end - start,
    ref,
    cleanRef(ref),
    text(row.repo),
    role === "reviewer" || role === "orchestrator" || role === "unknown" ? role : "implementer",
    text(row.event),
    text(row.ts),
    text(row.trace_id),
    payload,
  );
  return 0;
}

function indexSource(
  sql: ReturnType<typeof inserts>,
  source: Source,
  ordinal: number,
  hash: typeof digest,
) {
  const { id, stream, path, dev, ino, stamp, bytes } = source;
  if (typeof dev !== "string" || typeof ino !== "string")
    throw new ScannerRequired("Lossless file identity required");
  count(id);
  let lines = 0;
  let usage = 0;
  let start = 0;
  while (start < bytes.length) {
    let end = start;
    while (end < bytes.length && bytes[end] !== 10 && bytes[end] !== 13) end++;
    usage += indexLine(sql, source, { line: lines++, start, end }, hash);
    start = end + (bytes[end] === 13 && bytes[end + 1] === 10 ? 2 : 1);
  }
  const anchor = bytes.length
    ? createHash("sha256").update(bytes.subarray(-4096)).digest("hex")
    : "";
  sql.segment.run(id, stream, ordinal, path, dev, ino, bytes.length, anchor, lines, stamp, usage);
  return { lines, usage };
}

export type View = {
  generation: string;
  revision: string;
  segments: Map<number, { bytes: Buffer; base: number }>;
};
export function rebuild(db: DatabaseSync, snapshot: Snapshot, hash = digest): View {
  const { ledger, generation, revision, boot, order } = snapshot;
  const segments = new Map<number, { bytes: Buffer; base: number }>();
  db.exec("BEGIN IMMEDIATE");
  try {
    db.exec(schema);
    db.exec(
      "DELETE FROM meta; DELETE FROM segments; DELETE FROM decisions; DELETE FROM usage_run_keys; DELETE FROM identities",
    );
    const sql = inserts(db);
    let total = 0;
    let base = 0;
    const ordinal = { decision: 0, usage: 0 };
    for (const source of snapshot.sources) {
      const bytes = Buffer.from(source.bytes);
      const { lines, usage } = indexSource(
        sql,
        { ...source, bytes },
        ordinal[source.stream]++,
        hash,
      );
      segments.set(source.id, { bytes, base });
      if (source.stream === "decision") base = count(base + lines);
      total = count(total + usage);
    }
    db.prepare("INSERT INTO meta VALUES(1,1,?,?,?,?,?,?,?,?,?,?)").run(
      ledger,
      boot.kind,
      boot.value,
      generation,
      order?.mode ?? null,
      order?.identity ?? null,
      count(order?.offset ?? 0),
      order?.anchor ?? null,
      total,
      revision,
    );
    db.exec("COMMIT");
    return { generation, revision, segments };
  } catch (error) {
    if (db.isTransaction) db.exec("ROLLBACK");
    throw error;
  }
}
