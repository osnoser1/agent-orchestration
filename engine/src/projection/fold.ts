import { Buffer, isUtf8 } from "node:buffer";
import type { DatabaseSync, StatementSync } from "node:sqlite";

import { cleanRef } from "./clean-ref.ts";
import type { digest } from "./sqlite.ts";

export type Source = {
  id: number;
  stream: "decision" | "usage";
  path: string;
  dev: string;
  ino: string;
  stamp: string;
  bytes: Buffer;
};
export class ScannerRequired extends Error {}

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

const columns = "SELECT segment,line,byte_start,byte_len FROM decisions WHERE ";
export const points = {
  ref: columns + "ref_key IS ?",
  attempt: columns + "ref_raw=? AND role=? AND event IN ('select','complete')",
  raw: columns + "ref_raw=?",
  repo: columns + "repo_raw=? AND ref_raw=?",
  event: columns + "event=?",
  trace: columns + "trace_id=?",
  identity: "SELECT 1 FROM identities WHERE key=? LIMIT 1",
  usage: "SELECT segment,byte_start,byte_len FROM usage_run_keys WHERE digest=?",
  meta: "SELECT generation,revision,usage_count FROM meta WHERE singleton=1",
};
