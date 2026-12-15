import assert from "node:assert/strict";
import { Buffer } from "node:buffer";
import { mkdtempSync, readFileSync, rmSync, statSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { DatabaseSync } from "node:sqlite";
import { test } from "node:test";

import fc from "fast-check";

import { parseReport, receiptStream } from "./receipt.ts";

const fixture = {
  STATUS: "DONE",
  PR: null,
  HEAD: null,
  CHECKS: "unit: passed",
  OBSTACLES: ["review unavailable"],
  VERIFICATION: [
    { command: "pnpm test", exit_code: 0 },
    { command: "pnpm lint", exit_code: 1 },
  ],
  SUMMARY: "Validated",
};

function fenced(data: object): string {
  return "STATUS: DONE\r\n```orch-receipt\r\n" + JSON.stringify(data) + "\r\n```\r\n";
}

async function run(data: object): Promise<Record<string, unknown>> {
  return (await receiptStream(JSON.stringify(data))) as Record<string, unknown>;
}

void test("intake validates fenced receipts and optional sidecars", () => {
  assert.deepEqual(
    parseReport(JSON.stringify({ observations: [42, { report: fenced(fixture) }] })),
    fixture,
  );
  assert.deepEqual(parseReport("STATUS: DONE", JSON.stringify(fixture)), fixture);
  assert.equal(parseReport("STATUS: DONE"), null);
  assert.deepEqual(
    parseReport(JSON.stringify({ a: fenced(fixture), b: fenced(fixture) })),
    fixture,
  );
  for (const [name, text, sidecar] of [
    ["malformed", fenced({ ...fixture, OBSTACLES: "error" })],
    ["too long", fenced({ ...fixture, SUMMARY: "line\n".repeat(8) + "last" })],
    ["conflicting blocks", fenced(fixture) + fenced({ ...fixture, CHECKS: "different" })],
    ["unclosed", "~~~orch-receipt\n{}"],
    ["different sidecar", fenced(fixture), JSON.stringify({ ...fixture, HEAD: "1".repeat(40) })],
    ["incomplete SHA", fenced({ ...fixture, HEAD: "1".repeat(7) })],
    [
      "credentials in PR URL",
      fenced({ ...fixture, PR: "https://user:p@host/owner/repo/pull/4", HEAD: "1".repeat(40) }),
    ],
  ] as const) {
    assert.throws(() => parseReport(text, sidecar), Error, name);
  }
});

void test("summary is byte-budgeted with explicit omitted counts", async (t) => {
  const dir = mkdtempSync(join(tmpdir(), "receipt-budget-"));
  t.after(() => rmSync(dir, { recursive: true }));
  await fc.assert(
    fc.asyncProperty(
      fc.integer({ min: 256, max: 4096 }),
      fc.array(fc.string(), { maxLength: 15 }),
      async (budget, extra) => {
        const r = {
          ...fixture,
          CHECKS: "😀".repeat(1200),
          OBSTACLES: ["💥".repeat(1200), ...extra],
          PR: "https://example.org/" + "a".repeat(1000) + "/pull/7",
          HEAD: "1".repeat(64),
        };
        const result = await run({
          mode: "intake",
          directory: join(dir, "archive"),
          checkout: dir,
          budget,
          raw: Buffer.from(fenced(r)).toString("base64"),
          expectedRepo: "example.org/" + "a".repeat(1000),
        });
        assert.equal(typeof result.summary, "string");
        const json = result.summary as string;
        assert.ok(Buffer.byteLength(json + "\n") <= budget);
        const view = JSON.parse(json) as {
          OBSTACLES?: string[];
          omitted: { OBSTACLES: number; CHECKS: number };
        };
        assert.equal((view.OBSTACLES?.length ?? 0) + view.omitted.OBSTACLES, r.OBSTACLES.length);
        assert.equal(view.omitted.CHECKS, 1);
      },
    ),
    { numRuns: 30 },
  );
});

void test("queries verify exact report bytes and modes before returning evidence", async (t) => {
  const dir = mkdtempSync(join(tmpdir(), "receipt-test-"));
  t.after(() => rmSync(dir, { recursive: true }));
  const directory = join(dir, "archive");
  const original = Buffer.concat([Buffer.from(fenced(fixture)), Buffer.from([0xff])]);
  const intake = {
    mode: "intake",
    directory,
    raw: original.toString("base64"),
    checkout: dir,
    declared: "done",
  };
  const archived = await run(intake);
  assert.equal(archived.check, "no-head");
  const pointer = archived.pointer as { path: string; mode: string };
  assert.equal(pointer.mode, "0600");
  assert.equal(statSync(pointer.path).mode & 0o777, 0o600);
  assert.equal(statSync(directory).mode & 0o777, 0o700);
  assert.deepEqual(readFileSync(pointer.path), original);
  assert.deepEqual((await run(intake)).pointer, pointer);
  const query = { mode: "errors", directory, check: archived.check, pointer };
  const output = (await run(query)).summary as string;
  assert.ok(output.includes("pnpm lint"));
  assert.ok(!output.includes("pnpm test"));
  writeFileSync(pointer.path, Buffer.from(fenced(fixture)));
  assert.deepEqual(await run(query), { failure: true });
});

void test("digest reads terminal assistant output and returns only receipt fields", async (t) => {
  const dir = mkdtempSync(join(tmpdir(), "receipt-digest-test-"));
  t.after(() => rmSync(dir, { recursive: true }));
  const path = join(dir, "rollout.jsonl");
  const row = (role: string, text: string) =>
    JSON.stringify({
      type: "response_item",
      payload: {
        type: "message",
        role,
        phase: "final_answer",
        content: [{ type: "output_text", text }],
      },
    });
  const event = (type: string) =>
    JSON.stringify({ type: "event_msg", payload: { type, turn_id: "turn" } });
  const answer = row("assistant", fenced(fixture));
  const sequence = [event("task_started"), answer, row("user", "private")];
  writeFileSync(path, sequence.join("\n") + "\n");
  assert.deepEqual(await run({ mode: "digest", source: "codex", path }), { failure: true });
  writeFileSync(path, [...sequence, event("task_complete")].join("\n") + "\n");
  assert.deepEqual(await run({ mode: "digest", source: "codex", path }), { receipt: fixture });
  const resumed = [...sequence, event("task_complete"), answer];
  writeFileSync(path, resumed.join("\n") + "\n");
  assert.deepEqual(await run({ mode: "digest", source: "codex", path }), { failure: true });

  const dbPath = join(dir, "t3.sqlite");
  const db = new DatabaseSync(dbPath);
  db.exec(`
    CREATE TABLE orchestration_v2_projection_runs(run_id, thread_id, status, completed_at);
    CREATE TABLE orchestration_v2_projection_messages(run_id, thread_id, role, streaming, node_id, created_at, message_id, payload_json);
    CREATE TABLE orchestration_v2_projection_nodes(node_id, parent_node_id, run_id, thread_id, kind);
    INSERT INTO orchestration_v2_projection_nodes VALUES
      ('root', NULL, 'run', 'thread', 'root_turn'),
      ('message', 'root', 'run', 'thread', 'assistant_message'),
      ('other', 'parallel', 'run', 'thread', 'assistant_message'),
      ('item:thinking:final', 'root', 'run', 'thread', 'assistant_message'),
      ('stream', 'root', 'run', 'thread', 'assistant_message');
    CREATE TABLE orchestration_v2_projection_run_attempts(run_id, attempt_ordinal, root_node_id);
    INSERT INTO orchestration_v2_projection_runs VALUES ('run', 'thread', 'completed', 'date');
    INSERT INTO orchestration_v2_projection_run_attempts VALUES ('run', 1, 'root');
  `);
  const insert = db.prepare(
    "INSERT INTO orchestration_v2_projection_messages VALUES ('run', 'thread', ?, ?, ?, 'date', ?, ?)",
  );
  insert.run(
    "assistant",
    0,
    "message",
    "1",
    JSON.stringify({ text: "STATUS: BLOCKED\nprivate prose" }),
  );
  insert.run("assistant", 0, "other", "2", JSON.stringify({ text: fenced(fixture) }));
  insert.run("assistant", 0, "item:thinking:final", "3", JSON.stringify({ text: fenced(fixture) }));
  insert.run("assistant", 1, "stream", "4", JSON.stringify({ text: fenced(fixture) }));
  db.close();
  const source = readFileSync(dbPath);
  assert.deepEqual(await run({ mode: "digest", source: "t3", path: dbPath, run: "run" }), {
    receipt: {
      STATUS: "BLOCKED",
      PR: null,
      HEAD: null,
      CHECKS: "",
      OBSTACLES: [],
      VERIFICATION: [],
      SUMMARY: "",
    },
  });
  assert.deepEqual(readFileSync(dbPath), source);
});
