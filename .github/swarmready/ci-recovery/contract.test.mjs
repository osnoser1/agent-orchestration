import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { classifyFailure, parseSignatures } from "./classifier.js";
import { recover } from "./github.js";

const stamp = (second) => `2026-01-01T00:00:0${second}.0000000Z `;
const run = {
  id: 42, workflow_id: 7, run_number: 12, created_at: "2026-01-01T00:00:00Z",
  run_attempt: 1, status: "completed", conclusion: "failure", event: "pull_request",
  path: ".github/workflows/typescript.yml", head_branch: "topic", head_sha: "a".repeat(40),
  head_repository: { full_name: "example/project" }, pull_requests: [{ number: 5 }],
};
const options = { runId: 42, repository: "example/project", defaultBranch: "main", workflowPaths: [run.path] };
const signatures = parseSignatures(JSON.parse(readFileSync(new URL("signatures.json", import.meta.url), "utf8")));
const step = (name, number, conclusion, start, end) => ({
  name, number, status: "completed", conclusion,
  started_at: `2026-01-01T00:00:0${start}Z`, completed_at: `2026-01-01T00:00:0${end}Z`,
});
const infra = [
  stamp(0) + "##[group]Run setup", stamp(0) + "##[endgroup]",
  stamp(1) + "npm error code ECONNRESET", stamp(2) + "##[error]Process completed with exit code 1.",
  stamp(5) + "Cleaning up orphan processes",
].join("\n") + "\n";
const mixed = [
  stamp(0) + "##[group]Run setup", stamp(0) + "##[endgroup]", stamp(1) + "npm error code ECONNRESET",
  stamp(2) + "##[group]Run test", stamp(2) + "##[endgroup]", stamp(3) + "AssertionError: failed",
  stamp(4) + "##[error]Process completed with exit code 1.", stamp(5) + "Cleaning up orphan processes",
].join("\n") + "\n";

async function simulate({ log = infra, steps = [step("Run setup", 1, "failure", 0, 4)], moved = false, newer = false } = {}) {
  let attempt = 1;
  let writes = 0;
  const summaries = [];
  const request = async (path, data) => {
    if (data !== undefined) {
      assert.equal(path, "/actions/runs/42/rerun-failed-jobs");
      writes += 1;
      attempt = 2;
      return Response.json({});
    }
    if (path === "/actions/runs/42") return Response.json({ ...run, run_attempt: attempt });
    if (path.startsWith("/actions/runs/42/attempts/1/jobs?"))
      return Response.json({ total_count: 1, jobs: [{ id: 1, status: "completed", conclusion: "failure", steps }] });
    if (path === "/pulls/5") return Response.json({ state: "open", head: {
      sha: moved ? "b".repeat(40) : run.head_sha, ref: run.head_branch, repo: run.head_repository,
    } });
    if (path.startsWith("/actions/workflows/7/runs?")) {
      const candidates = newer ? [{ ...run, id: 43, run_number: 13 }, run] : [run];
      return Response.json({ total_count: candidates.length, workflow_runs: candidates });
    }
    throw new Error(`Unexpected request: ${path}`);
  };
  const download = async () => Buffer.from(log);
  await recover({ ...options, signatures }, request, download, (line) => summaries.push(line));
  await recover({ ...options, signatures }, request, download, (line) => summaries.push(line));
  return { writes, summaries };
}

assert.equal((await simulate()).writes, 1, "a current transient failure retries only once");
assert.equal((await simulate({ moved: true })).writes, 0, "a moved PR head does not retry");
assert.equal((await simulate({ newer: true })).writes, 0, "a superseded run does not retry");
const mixedSteps = [step("Run setup", 1, "success", 0, 2), step("Run test", 2, "failure", 2, 4)];
assert.equal((await simulate({ log: mixed, steps: mixedSteps })).writes, 0, "a successful-step network error does not mask an assertion failure");
const mixedPnpm = mixed.replace("npm error code ECONNRESET", "ERR_PNPM_META_FETCH_FAIL GET https://registry.example/x: ECONNRESET");
assert.equal((await simulate({ log: mixedPnpm, steps: mixedSteps })).writes, 0, "a successful-step pnpm error does not mask an assertion failure");

function failureLog(message) {
  return [stamp(0) + "##[group]Run setup", stamp(0) + "##[endgroup]", stamp(1) + message,
    stamp(2) + "##[error]Process completed with exit code 1.", stamp(5) + "Cleaning up orphan processes"].join("\n") + "\n";
}
const transientCases = [
  ["ERR_PNPM_META_FETCH_FAIL GET https://registry.example/x: ECONNRESET", "infrastructure"],
  ["ERR_PNPM_META_FETCH_FAIL GET https://registry.example/x: EAI_AGAIN", "infrastructure"],
  ["ERR_PNPM_FETCH_FAIL GET https://registry.example/x: ETIMEDOUT", "infrastructure"],
  ["ERR_PNPM_FETCH_503 GET https://registry.example/x", "infrastructure"],
  ["fatal: unable to access 'https://example.invalid/repo': The requested URL returned error: 502", "infrastructure"],
  ["fatal: read ECONNRESET", "infrastructure"],
  ["curl: (22) The requested URL returned error: 503", "infrastructure"],
  ["##[error]The runner has received a shutdown signal.", "infrastructure"],
  ["##[error]Process completed with exit code 137.", "environment"],
  ["##[error]Unable to find Node version '26'", "environment"],
];
for (const [line, expected] of transientCases) {
  const log = failureLog(line);
  const result = classifyFailure({ complete: true, logs: [log], jobSteps: [[step("Run setup", 1, "failure", 0, 4)]] }, signatures);
  assert.equal(result.classification, expected, line);
  assert.equal((await simulate({ log })).writes, 1, line);
}
for (const line of ["ERR_PNPM_NO_MATCHING_VERSION package", "ERR_PNPM_META_FETCH_FAIL GET https://registry.example/x: 404", "fatal: repository not found", "fatal: returned error: 403"]) {
  const log = failureLog(line);
  assert.equal(classifyFailure({ complete: true, logs: [log], jobSteps: [[step("Run setup", 1, "failure", 0, 4)]] }, signatures).classification, "functional-defect", line);
  assert.equal((await simulate({ log })).writes, 0, line);
}
