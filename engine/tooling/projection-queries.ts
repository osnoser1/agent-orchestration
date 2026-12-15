import { Buffer } from "node:buffer";
import { createHash } from "node:crypto";
import type { DatabaseSync, SQLOutputValue } from "node:sqlite";

import { pythonRegex } from "../src/parity/regex.ts";
import {
  decode,
  indexLine,
  inserts,
  points,
  ScannerRequired,
  type Source,
  type Entry,
} from "../src/projection/fold.ts";
import { schema } from "../src/projection/schema.ts";
import { count, digest } from "../src/projection/sqlite.ts";

const orderPrefix = pythonRegex('^\\{"_ledger_order":\\d{1,20},');
type Predicate =
  | { kind: "raw"; ref: string }
  | { kind: "repo"; repo: string; ref: string }
  | { kind: "event"; event: string }
  | { kind: "trace"; trace: string };
type Row = Record<string, SQLOutputValue>;
type Revision = { generation: string; revision: string };
type Candidates = Revision & {
  rows: { position: number; segment: number; start: number; bytes: Buffer; entry: Entry }[];
};
type Projection = Revision & {
  queryRef: (key: string | null) => Candidates;
  attempt: (ref: string, role: string, repo: string) => Candidates & { repo: string };
  decisionCandidates: (predicate: Predicate) => Candidates;
  usageKeys: (
    keys: string[],
    identities?: string[],
  ) => Revision & { total: number; recorded: string[]; identities: string[] };
  hasIdentity: (key: string) => Revision & { found: boolean };
};

function slice(view: View, row: Row, orderedAttempt = false) {
  const segment = count(row.segment);
  const source = view.segments.get(segment);
  const start = count(row.byte_start);
  const end = count(start + count(row.byte_len));
  if (!source || end > source.bytes.length) throw new ScannerRequired("Invalid canonical range");
  const bytes = source.bytes.subarray(start, end);
  const payload = bytes.toString();
  const entry = decode(orderedAttempt ? payload.replace(orderPrefix, "{") : payload);
  if (!entry) throw new ScannerRequired("Missing canonical row");
  return { segment, start, bytes, entry, base: source.base };
}

export function refresh(db: DatabaseSync, snapshot: Snapshot, hash = digest): Projection {
  const view = rebuild(db, snapshot, hash);
  const ordered =
    snapshot.order !== null || snapshot.sources.some((source) => source.stream === "usage");
  const { generation, revision } = view;
  const meta = db.prepare(points.meta);
  const usage = db.prepare(points.usage);
  const identity = db.prepare(points.identity);
  function current() {
    const row = meta.get();
    if (row?.generation !== generation || row.revision !== revision)
      throw new ScannerRequired("Stale projection");
    return count(row.usage_count);
  }
  function decisions(sql: string, params: (string | null)[], attempt = false) {
    current();
    const rows = db
      .prepare(sql)
      .all(...params)
      .map((row) => {
        const { segment, start, bytes, entry, base } = slice(view, row, attempt && ordered);
        if (!attempt) delete entry._ledger_order;
        return {
          position: count(base + count(row.line)),
          segment,
          start,
          bytes: Buffer.from(bytes),
          entry,
        };
      });
    rows.sort((a, b) => a.position - b.position);
    return { generation, revision, rows };
  }
  function decisionCandidates(predicate: Predicate) {
    switch (predicate.kind) {
      case "raw":
        return decisions(points.raw, [predicate.ref]);
      case "repo":
        return decisions(points.repo, [predicate.repo, predicate.ref]);
      case "trace":
        return decisions(points.trace, [predicate.trace]);
      case "event":
        if (predicate.event === "usage" || predicate.event === "quota-sample")
          throw new ScannerRequired("Telemetry scope");
        return decisions(points.event, [predicate.event]);
    }
  }
  function usageKeys(keys: string[], identities: string[] = []) {
    const total = current();
    const recorded: string[] = [];
    for (const key of new Set(keys)) {
      let matched = false;
      for (const row of usage.all(hash(key))) {
        const { entry } = slice(view, row);
        if (entry.event !== "usage") throw new ScannerRequired("Invalid usage candidate");
        if (entry.run_key === key) matched = true;
      }
      if (matched) recorded.push(key);
    }
    const seen = [...new Set(identities)].filter((key) => identity.get(key) !== undefined);
    return { generation, revision, total, recorded, identities: seen };
  }
  return {
    generation,
    revision,
    decisionCandidates,
    usageKeys,
    queryRef: (key: string | null) => decisions(points.ref, [key]),
    attempt: (ref: string, role: string, repo: string) => ({
      ...decisions(points.attempt, [ref, role], true),
      repo,
    }),
    hasIdentity: (key: string) => {
      current();
      return { generation, revision, found: identity.get(key) !== undefined };
    },
  };
}

export type Snapshot = {
  ledger: string;
  generation: string;
  revision: string;
  boot: { kind: string; value: string };
  order: { mode: "S" | "M" | null; identity: string; offset: number; anchor: string } | null;
  sources: Source[];
};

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

type View = {
  generation: string;
  revision: string;
  segments: Map<number, { bytes: Buffer; base: number }>;
};
function rebuild(db: DatabaseSync, snapshot: Snapshot, hash = digest): View {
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
