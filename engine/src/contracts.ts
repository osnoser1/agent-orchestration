import { pythonRegex } from "./parity/regex.ts";

export const envelopeByteBudget = 16_384;
const cursor = pythonRegex(String.raw`\Ap[1-9][0-9]{0,8}-[a-f0-9]{16}\Z`);

type RecordValue = Record<string, unknown>;

export function record(value: unknown): value is RecordValue {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

export type EnvelopeV1 = {
  schema: 1;
  ok: boolean;
  decision: { kind: "ok" | "error" | "action"; code: number; summary: string; next: string | null };
  warnings: string[];
  data: RecordValue;
  truncated: boolean;
  next_cursor: string | null;
};

export function isEnvelopeV1(value: unknown): value is EnvelopeV1 {
  if (!record(value) || !record(value.decision)) return false;
  const { decision, next_cursor: next } = value;
  return (
    value.schema === 1 &&
    typeof value.ok === "boolean" &&
    value.ok === (decision.code === 0) &&
    (decision.kind === "ok" || decision.kind === "action" || decision.kind === "error") &&
    Number.isInteger(decision.code) &&
    typeof decision.summary === "string" &&
    (decision.next === null || typeof decision.next === "string") &&
    Array.isArray(value.warnings) &&
    value.warnings.every((warning) => typeof warning === "string") &&
    record(value.data) &&
    typeof value.truncated === "boolean" &&
    (next === null || (value.truncated && typeof next === "string" && cursor.test(next)))
  );
}

type RpcId = string | number | null;
type RpcOutput = { status: number; stderr: string } & ({ stdout: string } | { output: EnvelopeV1 });
export type RpcResponse = { jsonrpc: "2.0"; id: RpcId } & (
  | { result: RpcOutput }
  | { error: { code: number; message: string; data?: unknown } }
);

export function isRpcResponse(value: unknown): value is RpcResponse {
  if (!record(value) || value.jsonrpc !== "2.0") return false;
  if (
    value.id !== null &&
    typeof value.id !== "string" &&
    !(typeof value.id === "number" && Number.isFinite(value.id))
  )
    return false;
  if ("error" in value) {
    return (
      !("result" in value) &&
      record(value.error) &&
      Number.isInteger(value.error.code) &&
      typeof value.error.message === "string"
    );
  }
  const result = value.result;
  if (!record(result) || !Number.isInteger(result.status) || typeof result.stderr !== "string")
    return false;
  if ("output" in result)
    return (
      !("stdout" in result) &&
      isEnvelopeV1(result.output) &&
      result.status === result.output.decision.code
    );
  return typeof result.stdout === "string";
}

const eventFields = {
  SelectClaimed: ["ref", "run_id", "provider", "model"],
  RunCompleted: ["ref", "run_id", "outcome"],
  ReviewRoundRecorded: ["ref", "run_id", "result"],
  GateEvaluated: ["ref", "gate", "reason"],
  PlanItemTransitioned: ["plan", "item", "previous", "state"],
  FrictionObserved: ["ref", "category", "severity", "note"],
  OwnerDecisionRecorded: ["plan", "item", "text"],
  QuotaSampled: ["provider", "scope", "state"],
} as const;

type EventKind = keyof typeof eventFields;
export type EventV1 = {
  [Kind in EventKind]: {
    schema: 1;
    event: Kind;
    ts: string;
    skill_version: string;
    data: Record<(typeof eventFields)[Kind][number], string>;
  };
}[EventKind];

function isEventKind(value: unknown): value is EventKind {
  return typeof value === "string" && Object.hasOwn(eventFields, value);
}

export function isEventV1(value: unknown): value is EventV1 {
  if (
    !record(value) ||
    value.schema !== 1 ||
    typeof value.ts !== "string" ||
    typeof value.skill_version !== "string" ||
    !isEventKind(value.event)
  )
    return false;
  const { data } = value;
  return record(data) && eventFields[value.event].every((key) => typeof data[key] === "string");
}

export function daemonReply(value: unknown): boolean {
  return (
    record(value) &&
    value.jsonrpc === "2.0" &&
    "id" in value &&
    record(value.result) &&
    ((Number.isInteger(value.result.pid) && typeof value.result.engine_version === "string") ||
      (typeof value.result.epoch === "string" &&
        Array.isArray(value.result.events) &&
        Number.isSafeInteger(value.result.next_seq) &&
        Number.isSafeInteger(value.result.oldest_seq) &&
        typeof value.result.truncated === "boolean"))
  );
}
