export const schema = `
CREATE TABLE IF NOT EXISTS meta(
 singleton INTEGER PRIMARY KEY CHECK(singleton=1), schema INTEGER, ledger TEXT, boot_kind TEXT,
 boot_value TEXT, generation TEXT, layout TEXT, order_identity TEXT, order_offset INTEGER,
 order_anchor TEXT, usage_count INTEGER, revision TEXT);
CREATE TABLE IF NOT EXISTS segments(
 id INTEGER PRIMARY KEY, stream TEXT, ordinal INTEGER, path TEXT, dev TEXT, ino TEXT,
 offset INTEGER, anchor_hash TEXT, physical_lines INTEGER, source_stamp TEXT, usage_count INTEGER,
 UNIQUE(stream,ordinal));
CREATE TABLE IF NOT EXISTS decisions(
 segment INTEGER, line INTEGER, byte_start INTEGER, byte_len INTEGER,
 ref_raw TEXT, ref_key TEXT, repo_raw TEXT, role TEXT, event TEXT, ts TEXT, trace_id TEXT,
 payload TEXT, PRIMARY KEY(segment,line));
CREATE INDEX IF NOT EXISTS by_key ON decisions(ref_key,segment,line);
CREATE INDEX IF NOT EXISTS by_attempt ON decisions(ref_raw,role,event,repo_raw);
CREATE INDEX IF NOT EXISTS by_repo ON decisions(repo_raw,ref_raw,ts);
CREATE INDEX IF NOT EXISTS by_event ON decisions(event,ts);
CREATE INDEX IF NOT EXISTS by_trace ON decisions(trace_id);
CREATE TABLE IF NOT EXISTS usage_run_keys(
 digest BLOB, segment INTEGER, byte_start INTEGER, byte_len INTEGER,
 PRIMARY KEY(digest,segment,byte_start)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS identities(
 key TEXT, segment INTEGER, byte_start INTEGER,
 PRIMARY KEY(key,segment,byte_start)) WITHOUT ROWID;`;
