import assert from "node:assert/strict";
import { Buffer } from "node:buffer";
import { mkdtempSync, readFileSync, rmSync, statSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { DatabaseSync } from "node:sqlite";
import { test } from "node:test";

import fc from "fast-check";

import { parseReport, receiptStream, receiptSummary } from "./receipt.ts";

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
  for (const [name, text, sidecar] of [
    ["malformed", fenced({ ...fixture, OBSTACLES: "error" })],
    ["too long", fenced({ ...fixture, SUMMARY: "line\n".repeat(8) + "last" })],
    ["duplicates", fenced(fixture) + fenced(fixture)],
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

void test("summary is byte-budgeted with explicit omitted counts", () => {
  fc.assert(
    fc.property(
      fc.integer({ min: 256, max: 4096 }),
      fc.array(fc.string(), { maxLength: 15 }),
      (budget, extra) => {
        const r = {
          ...fixture,
          CHECKS: "😀".repeat(1200),
          OBSTACLES: ["💥".repeat(1200), ...extra],
          PR: "https://example.org/" + "a".repeat(1000) + "/pull/7",
          HEAD: "1".repeat(64),
        };
        const pointer = {
          path: "/" + "😀".repeat(100),
          mode: "0600",
          sha256: "f".repeat(64),
        } as const;
        const json = receiptSummary(
          { receipt: r, check: "head-mismatch", pointer, sidecar: pointer },
          budget,
        );
        assert.ok(Buffer.byteLength(json + "\n") <= budget);
        const view = JSON.parse(json) as {
          OBSTACLES?: string[];
          omitted: { OBSTACLES: number; CHECKS: number };
        };
        assert.equal((view.OBSTACLES?.length ?? 0) + view.omitted.OBSTACLES, r.OBSTACLES.length);
        assert.equal(view.omitted.CHECKS, 1);
      },
    ),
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
  writeFileSync(path, row("assistant", fenced(fixture)) + "\n" + row("user", "private") + "\n");
  assert.deepEqual(await run({ mode: "digest", source: "codex", path }), { receipt: fixture });

  const dbPath = join(dir, "t3.sqlite");
  const db = new DatabaseSync(dbPath);
  db.exec(`
    CREATE TABLE orchestration_v2_projection_runs(run_id, thread_id, status, completed_at);
    CREATE TABLE orchestration_v2_projection_messages(run_id, thread_id, role, streaming, node_id, created_at, message_id, payload_json);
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
    "root",
    "1",
    JSON.stringify({ text: "STATUS: BLOCKED\nprivate prose" }),
  );
  insert.run("assistant", 0, "child", "2", JSON.stringify({ text: fenced(fixture) }));
  insert.run("assistant", 1, "root", "3", JSON.stringify({ text: fenced(fixture) }));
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
