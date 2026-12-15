import { createReadStream } from "node:fs";
import { createInterface } from "node:readline";
import { DatabaseSync } from "node:sqlite";

import { pythonRegex } from "./parity/regex.ts";
import { parseReport, parseReceipt } from "./receipt.ts";

type DigestRequest = { mode: "digest"; source: "codex" | "t3"; path: string; run?: string };

const statusLine = pythonRegex(
  String.raw`^STATUS: (DONE|BLOCKED|INCOMPLETE|ESCALATE)(?:[ \t]+[^\r\n]*)?(?:\r?\n|\Z)`,
);
const prLine = pythonRegex(
  String.raw`^PR (https?://\S{1,512}), head ([a-f0-9]{40}|[a-f0-9]{64})(?:,[^\r\n]*)?\r?$`,
  "m",
);
const commitLine = pythonRegex(String.raw`^head:?[ \t]+([a-f0-9]{40}|[a-f0-9]{64})\r?$`, "im");

function recover(text: string) {
  const receipt = parseReport(text);
  if (receipt) return receipt;
  const status = statusLine.exec(text.trimStart());
  if (!status) return null;
  const delivery = prLine.exec(text);
  const commit = commitLine.exec(text);
  return parseReceipt(
    JSON.stringify({
      STATUS: status[1],
      PR: delivery?.[1] ?? null,
      HEAD: delivery?.[2] ?? commit?.[1]?.toLowerCase() ?? null,
      CHECKS: "",
      OBSTACLES: [],
      VERIFICATION: [],
      SUMMARY: "",
    }),
  );
}

type CodexRecord = {
  type?: string;
  payload?: {
    type?: string;
    role?: string;
    phase?: string;
    content?: ({ type?: string; text?: string } | null)[];
    message?: string;
    turn_id?: string;
  };
};

function codexRecord(line: string): CodexRecord | null {
  try {
    return JSON.parse(line) as CodexRecord | null;
  } catch {
    return null;
  }
}

function assistantFinal(record: CodexRecord): string | undefined {
  const payload = record.payload;
  if (payload?.phase !== "final_answer") return undefined;
  if (
    record.type === "event_msg" &&
    payload.type === "agent_message" &&
    typeof payload.message === "string"
  ) {
    return payload.message;
  }
  if (
    record.type !== "response_item" ||
    payload.type !== "message" ||
    payload.role !== "assistant" ||
    !Array.isArray(payload.content)
  )
    return undefined;
  return payload.content
    .flatMap((item) =>
      item?.type === "output_text" && typeof item.text === "string" ? [item.text] : [],
    )
    .join("\n");
}

async function codex(path: string): Promise<string | undefined> {
  const lines = createInterface({ input: createReadStream(path), crlfDelay: Infinity });
  let turn: string | undefined;
  let candidate: string | undefined;
  let final: string | undefined;
  for await (const line of lines) {
    const record = codexRecord(line);
    if (!record) continue;
    const event = record.type === "event_msg" ? record.payload?.type : undefined;
    const turnId = record.payload?.turn_id;
    if (event === "task_started" || event === "turn_started") {
      turn = turnId;
      candidate = undefined;
      final = undefined;
    } else if (event === "task_complete" || event === "turn_aborted") {
      if (turn !== undefined && turnId !== turn) continue;
      final = event === "task_complete" ? candidate : undefined;
      candidate = undefined;
      turn = undefined;
    } else {
      const text = assistantFinal(record);
      if (text !== undefined) {
        candidate = text;
        final = undefined;
      }
    }
  }
  return final;
}

function t3(path: string, run: string | undefined): string | undefined {
  const db = new DatabaseSync(path, { readOnly: true });
  try {
    const row = db
      .prepare(`
      SELECT json_extract(message.payload_json, '$.text') AS text
      FROM orchestration_v2_projection_messages AS message
      JOIN orchestration_v2_projection_runs AS run ON run.run_id = message.run_id
        AND run.thread_id = message.thread_id
      JOIN orchestration_v2_projection_nodes AS node ON node.node_id = message.node_id
        AND node.run_id = message.run_id AND node.thread_id = message.thread_id
      WHERE run.run_id = ? AND run.completed_at IS NOT NULL
        AND run.status IN ('completed', 'failed', 'cancelled', 'interrupted', 'rolled_back')
        AND message.role = 'assistant' AND message.streaming = 0
        AND node.kind = 'assistant_message' AND instr(node.node_id, ':thinking:') = 0
        AND node.parent_node_id = (
          SELECT root_node_id FROM orchestration_v2_projection_run_attempts
          WHERE run_id = run.run_id ORDER BY attempt_ordinal DESC LIMIT 1
        )
      ORDER BY message.created_at DESC, message.message_id DESC LIMIT 1
    `)
      .get(run ?? "");
    return typeof row?.text === "string" ? row.text : undefined;
  } finally {
    db.close();
  }
}

export async function digest(request: DigestRequest): Promise<object> {
  try {
    const text =
      request.source === "codex" ? await codex(request.path) : t3(request.path, request.run);
    const receipt = text === undefined ? null : recover(text);
    return receipt ? { receipt } : { failure: true };
  } catch {
    return { failure: true };
  }
}
