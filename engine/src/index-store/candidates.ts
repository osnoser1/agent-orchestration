import type { DatabaseSync, SQLOutputValue } from "node:sqlite";

import { decode, ScannerRequired } from "../projection/fold.ts";
import { points } from "../projection/queries.ts";
import { count, digest } from "../projection/sqlite.ts";
import { read, type Manifest } from "./cursor.ts";
import { fields } from "./wire.ts";

function valid(value: unknown): value is string {
  return (
    typeof value === "string" && !value.includes("\0") && Buffer.from(value).toString() === value
  );
}
function keys(value: unknown) {
  if (!Array.isArray(value) || !value.every(valid)) throw new ScannerRequired("Unsupported keys");
  return [...new Set(value)];
}
function predicate(query: unknown): [string, (string | null)[]] {
  if (fields(query, "kind key") && query.kind === "ref" && (query.key === null || valid(query.key)))
    return [points.ref, [query.key]];
  if (fields(query, "kind ref") && query.kind === "raw" && valid(query.ref))
    return [points.raw, [query.ref]];
  if (
    fields(query, "kind ref role") &&
    query.kind === "attempt" &&
    valid(query.ref) &&
    valid(query.role)
  )
    return [points.attempt, [query.ref, query.role]];
  if (
    fields(query, "kind ref repo") &&
    query.kind === "repo" &&
    valid(query.ref) &&
    valid(query.repo)
  )
    return [points.repo, [query.repo, query.ref]];
  return secondary(query);
}
function secondary(query: unknown): [string, (string | null)[]] {
  if (fields(query, "kind trace") && query.kind === "trace" && valid(query.trace))
    return [points.trace, [query.trace]];
  if (
    fields(query, "kind event") &&
    query.kind === "event" &&
    valid(query.event) &&
    !["usage", "quota-sample"].includes(query.event)
  )
    return [points.event, [query.event]];
  throw new ScannerRequired("Unsupported predicate");
}
export function candidates(
  db: DatabaseSync,
  ledger: string,
  files: Manifest,
  query: unknown,
): Record<string, unknown> {
  const identity = db.prepare(points.identity);
  if (fields(query, "kind key") && query.kind === "identity" && valid(query.key))
    return { found: !!identity.get(query.key) };
  const sources = new Map<number, { base: number; path: string }>();
  let base = 0;
  for (const row of db.prepare("SELECT * FROM segments ORDER BY stream,ordinal").all()) {
    sources.set(count(row.id), { base, path: String(row.path) });
    base = count(base + count(row.physical_lines));
  }
  function slice(row: Record<string, SQLOutputValue>) {
    const source = sources.get(count(row.segment));
    const index = files.findIndex((file) => ledger + file.suffix === source?.path);
    const file = files[index];
    if (!source || !file) throw new ScannerRequired("Missing segment");
    const start = count(row.byte_start);
    const bytes = read(ledger, file, start, count(row.byte_len));
    return { index, start, bytes, base: source.base };
  }
  if (fields(query, "kind keys identities") && query.kind === "usage") {
    const usage = db.prepare(points.usage);
    const recorded = keys(query.keys).filter((key) =>
      usage.all(digest(key)).some((row) => {
        const entry = decode(slice(row).bytes.toString());
        if (entry?.event !== "usage") throw new ScannerRequired("Invalid usage candidate");
        return entry.run_key === key;
      }),
    );
    return { recorded, identities: keys(query.identities).filter((key) => !!identity.get(key)) };
  }
  const [sql, params] = predicate(query);
  let remaining = 8_000_000;
  const rows = db
    .prepare(sql + " LIMIT 16385")
    .all(...params)
    .map((row, indexInReply) => {
      remaining -= count(row.byte_len);
      if (indexInReply >= 16384 || remaining < 0) throw new ScannerRequired("Too many candidates");
      const { index, start, bytes, base: preceding } = slice(row);
      return {
        index,
        start,
        bytes: bytes.toString("base64"),
        position: count(preceding + count(row.line)),
      };
    });
  return { rows: rows.sort((a, b) => a.position - b.position) };
}
