import { Buffer } from "node:buffer";
import type { DatabaseSync, SQLOutputValue } from "node:sqlite";

import { pythonRegex } from "../parity/regex.ts";
import { decode, rebuild, ScannerRequired, type Snapshot, type View, type Entry } from "./fold.ts";
import { count, digest } from "./sqlite.ts";

const orderPrefix = pythonRegex('^\\{"_ledger_order":\\d{1,20},');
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
export type Projection = Revision & {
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
