import { Buffer } from "node:buffer";
import { execFileSync } from "node:child_process";
import { readFileSync } from "node:fs";

import { pythonRegex } from "./parity/regex.ts";
import { readReport, storeReport, type Pointer } from "./receipt-archive.ts";

const statuses = ["DONE", "BLOCKED", "INCOMPLETE", "ESCALATE"];
const headChecks = [
  "invalid",
  "no-head",
  "wrong-repo",
  "unavailable",
  "head-mismatch",
  "forge",
  "checkout",
];

const shaPattern = pythonRegex(String.raw`^(?:[a-f0-9]{40}|[a-f0-9]{64})\Z`);
const prPattern = pythonRegex(
  String.raw`^https?://([a-z0-9.-]+(?::[0-9]+)?/[a-z0-9_.~/-]+?)/(?:-/)?(?:pull|pulls|merge_requests|pull-requests|pullrequest)/([1-9][0-9]{0,18})/?\Z`,
  "i",
);
const lineBreak = pythonRegex(String.raw`\r\n|[\r\n\u2028\u2029]`);
const bom = pythonRegex(String.raw`^\uFEFF`);
const fencePattern = pythonRegex(String.raw`^ {0,3}(` + "`{3,}" + String.raw`|~{3,})(.*)\Z`);

export const receiptFields = [
  "STATUS",
  "PR",
  "HEAD",
  "CHECKS",
  "OBSTACLES",
  "VERIFICATION",
  "SUMMARY",
];
export const receiptInstructions =
  'End with one fenced orch-receipt block containing the JSON object: STATUS (same as first line), PR (full URL or null), HEAD (full commit SHA or null), CHECKS (string), OBSTACLES (array of strings), VERIFICATION (array of {"command": string, "exit_code": integer}), SUMMARY (string, at most 8 lines). Use null HEAD only when there is no commit to verify. Keep secrets out of the receipt. In a shared checkout you may also save the same JSON to the path printed by git rev-parse --git-path orch-receipt.json.';

type Verification = { command: string; exit_code: number };
type Receipt = {
  STATUS: string;
  PR: string | null;
  HEAD: string | null;
  CHECKS: string;
  OBSTACLES: string[];
  VERIFICATION: Verification[];
  SUMMARY: string;
};

type Intake = {
  mode: "intake";
  raw: string;
  sidecar?: string;
  directory: string;
  checkout: string;
  expectedRepo?: string;
  declared?: string;
  expectPr: boolean;
  designBlock: boolean;
  budget?: unknown;
};
type Query = {
  mode: "summary" | "errors";
  pointer: Pointer;
  directory: string;
  sidecar?: Pointer;
  check: string;
  budget?: unknown;
};

function isObject(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function verification(value: unknown): value is Verification {
  return (
    isObject(value) &&
    Object.keys(value).length === 2 &&
    typeof value.command === "string" &&
    value.command.trim().length > 0 &&
    typeof value.exit_code === "number" &&
    Number.isSafeInteger(value.exit_code)
  );
}

export function parseReceipt(text: string): Receipt {
  const value: unknown = JSON.parse(text.replace(bom, ""));
  if (
    !isObject(value) ||
    Object.keys(value).length !== receiptFields.length ||
    typeof value.STATUS !== "string" ||
    !statuses.includes(value.STATUS) ||
    !(value.PR === null || (typeof value.PR === "string" && prPattern.test(value.PR))) ||
    !(value.HEAD === null || (typeof value.HEAD === "string" && shaPattern.test(value.HEAD))) ||
    (value.PR !== null && value.HEAD === null) ||
    typeof value.CHECKS !== "string" ||
    !Array.isArray(value.OBSTACLES) ||
    !value.OBSTACLES.every((item: unknown) => typeof item === "string") ||
    !Array.isArray(value.VERIFICATION) ||
    !value.VERIFICATION.every(verification) ||
    typeof value.SUMMARY !== "string" ||
    value.SUMMARY.split(lineBreak).length > 8
  ) {
    throw new Error("invalid receipt fields");
  }
  return {
    STATUS: value.STATUS,
    PR: value.PR,
    HEAD: value.HEAD,
    CHECKS: value.CHECKS,
    OBSTACLES: value.OBSTACLES,
    VERIFICATION: value.VERIFICATION.map(({ command, exit_code }) => ({ command, exit_code })),
    SUMMARY: value.SUMMARY,
  };
}

function* textValues(root: unknown): Generator<string> {
  const pending = [root];
  while (pending.length) {
    const value = pending.pop();
    if (typeof value === "string") yield value;
    else if (Array.isArray(value)) {
      for (let index = value.length - 1; index >= 0; index--) pending.push(value[index]);
    } else if (isObject(value)) pending.push(Object.values(value));
  }
}

function* reportBlocks(text: string): Generator<string> {
  let fence = "";
  let content: string[] | null = null;
  for (const line of text.split(lineBreak)) {
    const [, mark = "", info = ""] = fencePattern.exec(line) ?? [];
    if (!fence && mark) {
      fence = mark;
      if (info.trim() === "orch-receipt") content = [];
    } else if (fence && mark.startsWith(fence) && info.trim() === "") {
      if (content !== null) yield content.join("\n");
      content = null;
      fence = "";
    } else if (content !== null) {
      content.push(line);
    }
  }
  if (content !== null) throw new Error("unclosed receipt block");
}

export function parseReport(text: string, sidecar?: string): Receipt | null {
  let report: unknown = text;
  try {
    report = JSON.parse(text.replace(bom, ""));
  } catch {
    // Plain text reports share the same fenced format as adapter JSON string values.
  }
  const blocks: string[] = [];
  for (const value of textValues(report)) {
    for (const block of reportBlocks(value)) blocks.push(block);
  }
  if (blocks.length > 1) throw new Error("multiple receipt blocks");
  const inline = blocks[0] === undefined ? null : parseReceipt(blocks[0]);
  if (sidecar === undefined) return inline;
  const saved = parseReceipt(sidecar);
  if (inline && JSON.stringify(inline) !== JSON.stringify(saved)) {
    throw new Error("receipt block differs from sidecar");
  }
  return saved;
}

function observe(command: string, args: string[], cwd: string): string {
  try {
    return execFileSync(command, args, {
      cwd,
      encoding: "utf8",
      stdio: ["ignore", "pipe", "ignore"],
      timeout: 5000,
      maxBuffer: 4096,
    })
      .trim()
      .toLowerCase();
  } catch {
    return "";
  }
}

function verifyHead(receipt: Receipt, request: Intake): string {
  if (receipt.HEAD === null) return "no-head";
  const [, repo = "", number = ""] = receipt.PR?.match(prPattern) ?? [];
  if (repo) {
    const expected = request.expectedRepo?.toLowerCase();
    const actual = repo.toLowerCase();
    if (
      expected?.includes("/") !== true ||
      (actual !== expected && actual.slice(actual.indexOf("/") + 1) !== expected)
    )
      return "wrong-repo";
  }
  const forge = repo.toLowerCase().startsWith("github.com/") && repo.split("/").length === 3;
  const actual = forge
    ? observe(
        "gh",
        ["pr", "view", number, "--repo", repo, "--json", "headRefOid", "--jq", ".headRefOid"],
        request.checkout,
      )
    : observe("git", ["rev-parse", "--verify", "HEAD^{commit}"], request.checkout);
  if (!shaPattern.test(actual)) return "unavailable";
  if (actual !== receipt.HEAD) return "head-mismatch";
  return forge ? "forge" : "checkout";
}

type SummaryInput = {
  receipt: Receipt | null;
  check: string;
  pointer?: Pointer;
  sidecar?: Pointer | undefined;
};

function reportFields(r: Receipt | null, errorsOnly: boolean) {
  return {
    CHECKS: errorsOnly || !r || r.CHECKS === "" ? [] : [r.CHECKS],
    OBSTACLES: r?.OBSTACLES ?? [],
    VERIFICATION: r?.VERIFICATION.filter((step) => !errorsOnly || step.exit_code !== 0) ?? [],
    SUMMARY: errorsOnly || !r || r.SUMMARY === "" ? [] : r.SUMMARY.split(lineBreak),
  };
}

function appendField(
  output: Record<string, unknown>,
  key: string,
  values: unknown[],
  omitted: Record<string, number>,
  add: (key: string, value: unknown) => boolean,
): void {
  const kept: unknown[] = [];
  for (const value of values) {
    kept.push(value);
    const remaining = omitted[key] ?? 0;
    omitted[key] = remaining - 1;
    if (!add(key, kept)) {
      kept.pop();
      omitted[key] = remaining;
      if (kept.length) output[key] = kept;
      break;
    }
  }
}

export function receiptSummary(input: SummaryInput, budget: unknown, errorsOnly = false): string {
  const limit =
    typeof budget === "number" && Number.isSafeInteger(budget) && budget >= 256 ? budget : 1280;
  const r = input.receipt;
  const fields = reportFields(r, errorsOnly);
  const omitted = Object.fromEntries(
    Object.entries(fields).map(([key, values]) => [key, values.length]),
  );
  if (r && r.PR !== null) omitted.PR = 1;
  if (input.pointer) omitted.pointer = 1;
  if (input.sidecar) omitted.sidecar = 1;
  const output: Record<string, unknown> = { check: input.check, omitted };
  if (input.check === "invalid") output.error = "invalid receipt";
  const fits = () => Buffer.byteLength(JSON.stringify(output)) + 1 <= limit;
  const add = (key: string, value: unknown) => {
    output[key] = value;
    if (fits()) return true;
    delete output[key];
    return false;
  };
  if (r) {
    add("STATUS", r.STATUS);
    add("HEAD", r.HEAD);
    if (add("PR", r.PR)) delete omitted.PR;
  }
  for (const key of ["pointer", "sidecar"] as const) {
    if (input[key] && add(key, input[key])) delete omitted[key];
  }
  for (const [key, values] of Object.entries(fields))
    appendField(output, key, values, omitted, add);
  return JSON.stringify(output);
}

function decode(raw: string): string {
  return new TextDecoder("utf-8", { fatal: true }).decode(Buffer.from(raw, "base64"));
}

function intake(request: Intake): object {
  const report = Buffer.from(request.raw, "base64");
  const sidecar =
    request.sidecar === undefined ? undefined : Buffer.from(request.sidecar, "base64");
  let receipt: Receipt | null = null;
  let check = "missing";
  try {
    receipt = parseReport(
      report.toString("utf8"),
      request.sidecar === undefined ? undefined : decode(request.sidecar),
    );
    if (receipt) {
      if (typeof request.declared === "string" && request.declared.toUpperCase() !== receipt.STATUS)
        throw new Error();
      if (request.designBlock && receipt.STATUS !== "BLOCKED") throw new Error();
      if (request.expectPr && receipt.STATUS === "DONE" && receipt.PR === null) throw new Error();
      check = verifyHead(receipt, request);
    }
  } catch {
    receipt = null;
    check = "invalid";
  }
  if (check === "missing") return { check };
  const pointer = storeReport(request.directory, report);
  const saved = sidecar === undefined ? undefined : storeReport(request.directory, sidecar);
  const input = { receipt, check, pointer, sidecar: saved };
  return {
    check,
    pointer,
    sidecar: saved,
    status: receipt?.STATUS,
    pr: receipt?.PR,
    head: receipt?.HEAD,
    summary: receiptSummary(input, request.budget),
  };
}

function query(request: Query): object {
  if (!headChecks.includes(request.check)) return { failure: true };
  const read = (pointer: Pointer) => readReport(request.directory, pointer).toString("utf8");
  const text = read(request.pointer);
  const sidecar = request.sidecar ? read(request.sidecar) : undefined;
  const receipt = request.check === "invalid" ? null : parseReport(text, sidecar);
  return {
    summary: receiptSummary({ ...request, receipt }, request.budget, request.mode === "errors"),
  };
}

export async function receiptStream(input = readFileSync(0, "utf8")): Promise<object> {
  try {
    const request = JSON.parse(input) as
      | Intake
      | Query
      | Parameters<typeof import("./receipt-digest.ts").digest>[0];
    if (request.mode === "digest") {
      const { digest } = await import("./receipt-digest.ts");
      return await digest(request);
    }
    return request.mode === "intake" ? intake(request) : query(request);
  } catch {
    return { failure: true };
  }
}
