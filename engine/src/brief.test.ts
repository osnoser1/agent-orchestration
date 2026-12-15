import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import { test } from "node:test";

import { briefStream } from "./brief.ts";
import { pythonRegex } from "./parity/regex.ts";

const inputs =
  "GOAL: Fix the parser.\nCONTEXT / KNOWN FACTS: Quotes fail.\nVERIFICATION: Run parser tests.";
const waitTable = readFileSync(
  new URL("../../skills/agent-orchestration/references/harnesses.md", import.meta.url),
  "utf8",
);
const fixture = {
  mode: "compile",
  text: inputs,
  role: "implementer",
  header: ["SERVICE_TIER: default", "OWNER_LANGUAGE: es"],
  selection: "pool-a:engine-a@high",
  waitTable,
  harness: "t3",
  acks: false,
  ref: "EX-23",
  paths: [],
  reviewRequired: true,
  policy: {},
} as const;
const review = {
  head: "b".repeat(40),
  checks: ["lint"],
  rerun: false,
  command: "orch.py review-round --brief --ref EX-23 --head " + "b".repeat(40),
  blocking: ["security"],
  rounds: [
    {
      base: "a".repeat(40),
      head: "c".repeat(40),
      result: "findings",
      finding_classes: { security: 1 },
    },
  ],
};

function compileBrief(request: object) {
  const reply = briefStream(JSON.stringify(request));
  if ("error" in reply) throw new Error(reply.error);
  assert.ok("brief" in reply);
  return reply;
}

function checkBrief(text: string, role: string) {
  const reply = briefStream(JSON.stringify({ mode: "check", text, role }));
  assert.ok("missing" in reply);
  return reply.missing;
}

const common = [
  "GOAL",
  "CONTEXT / KNOWN FACTS",
  "VERIFICATION",
  "OWNER_LANGUAGE",
  "ACKS",
  "SELECTION",
  "SERVICE_TIER",
  "CONSTRAINTS",
  "WAITING",
  "REPORT",
  "IF BLOCKED",
];
const byRole = {
  implementer: [...common, "PUBLISH_MODE", "LANDING", "WORKER_SELF_REVIEW", "SELF_REVIEW_CAP"],
  orchestrator: [...common, "PUBLISH_MODE", "LANDING"],
  reviewer: [
    ...common,
    "REVIEWED HEAD",
    "PRIOR FINDINGS",
    "REVIEWED RANGES",
    "REVIEW VERIFICATION",
    "REVIEW FINDINGS",
    "DELTA BLOCKING CLASSES",
    "VERDICT",
  ],
} as const;

for (const role of ["implementer", "reviewer", "orchestrator"] as const) {
  void test(`lint checks each mandatory field for ${role}`, () => {
    const { brief } = compileBrief({
      ...fixture,
      role,
      ...(role === "reviewer" ? { review } : {}),
    });
    assert.deepEqual(checkBrief(brief, role), []);
    for (const field of byRole[role]) {
      const without = brief
        .split("\n")
        .filter((line) => !line.startsWith(field + ":"))
        .join("\n");
      assert.deepEqual(checkBrief(without, role), [field], field);
    }
  });
}

void test("compile defaults hold publication and preserve the bytes hashed in the receipt", () => {
  const { brief, brief_sha } = compileBrief(fixture);
  assert.ok(brief.includes("PUBLISH_MODE: ready+hold"));
  assert.ok(brief.includes("WORKER_SELF_REVIEW: cheap"));
  assert.ok(brief.includes("OWNER_LANGUAGE: es"));
  assert.ok(brief.includes("`t3_background_wait`"));
  assert.ok(brief.includes("DOC REVIEW: If editing or reviewing agent-facing docs"));
  for (const pruned of ["PHASE:", "REVIEWED HEAD:"]) assert.ok(!brief.includes(pruned));
  assert.equal(brief_sha, createHash("sha256").update(brief).digest("hex"));
  assert.deepEqual(compileBrief(fixture), { brief, brief_sha });
});

void test("compile applies explicit policy, path, stage and harness options", () => {
  const { brief } = compileBrief({
    ...fixture,
    harness: "Claude Code",
    phase: "prepare",
    paths: ["docs/AGENTS.md"],
    acks: true,
    selfReview: "none",
    publishMode: "queue-on-publish",
    reviewRequired: true,
    policy: { Implement: "Follow the parser guide", Land: "Use the repository adapter" },
  });
  for (const expected of [
    "PUBLISH_MODE: ready+hold",
    "WORKER_SELF_REVIEW: none",
    "Follow the parser guide",
    "Use the repository adapter",
    "ACKS: Report",
    "DOC REVIEW:",
    "PHASE: Preparation",
    "`Bash`",
  ])
    assert.ok(brief.includes(expected), expected);
  assert.ok(!brief.includes("SELF_REVIEW_CAP:"));
});

void test("compile includes review ranges and recorded findings; unknown harnesses use a blocking wait", () => {
  const { brief } = compileBrief({
    ...fixture,
    role: "reviewer",
    review,
    harness: "another harness",
  });
  for (const expected of [
    review.head,
    review.command,
    "c".repeat(40),
    "security=1",
    "lint",
    "One blocking command",
  ]) {
    assert.ok(brief.includes(expected), expected);
  }
  assert.ok(!brief.includes("PUBLISH_MODE:"));
  assert.ok(!brief.includes("WORKER_SELF_REVIEW:"));
});

void test("compiler rejects duplicate or foreign blocks and ignores headings in fenced examples", () => {
  assert.throws(
    () => compileBrief({ ...fixture, text: inputs + "\nGOAL: another" }),
    pythonRegex("keep one GOAL"),
  );
  assert.throws(
    () => compileBrief({ ...fixture, text: inputs + "\nPUBLISH_MODE: queue" }),
    pythonRegex("indent or quote a literal PUBLISH_MODE"),
  );
  assert.throws(
    () => compileBrief({ ...fixture, text: "GOAL: x\n```\nCONTEXT / KNOWN FACTS: sample\n```" }),
    pythonRegex("add a non-empty CONTEXT"),
  );
});

void test("keeps pasted workspace and uppercase context labels", () => {
  const text = inputs.replace(
    "CONTEXT / KNOWN FACTS: Quotes fail.",
    [
      "WORKSPACE: use the supplied checkout",
      "CONTEXT / KNOWN FACTS: Quotes fail.",
      "PR: the existing pull request",
      "**IMPORTANT:** Keep the public contract.",
    ].join("\n"),
  );
  const { brief } = compileBrief({ ...fixture, text });
  assert.ok(brief.includes("WORKSPACE: use the supplied checkout"));
  assert.ok(
    brief.includes("PR: the existing pull request\n**IMPORTANT:** Keep the public contract."),
  );
});

void test("repo verification defaults and coordinator milestones preserve overrides", () => {
  const policy = { Verification: "Run make verify", Review: "Follow the doc-review loop" };
  const text = inputs.split("\n").slice(0, 2).join("\n");
  const { brief } = compileBrief({
    ...fixture,
    text,
    policy,
    paths: ["src/**"],
    parent: "thread-123",
  });
  assert.ok(brief.includes("VERIFICATION: Run make verify"));
  assert.ok(brief.includes("COORDINATOR: thread-123"));
  const explicit = compileBrief({
    ...fixture,
    text: inputs,
    policy,
    role: "reviewer",
    review,
    paths: ["src/**"],
  });
  assert.ok(explicit.brief.includes("VERIFICATION: Run parser tests."));
  assert.ok(explicit.brief.includes("DOC REVIEW: Apply"));
  const inherited = compileBrief({ ...fixture, text, policy, role: "reviewer", review });
  assert.ok(inherited.brief.includes("\nVERIFICATION: Run make verify\n"));
});

void test("review history is evidence and a reviewer still needs a verification command", () => {
  const text = inputs.split("\n").slice(0, 2).join("\n");
  const vacantReview = { ...review, checks: [], rounds: [] };
  for (const record of [vacantReview, review]) {
    const req = { ...fixture, text, role: "reviewer", review: record };
    assert.throws(() => compileBrief(req), pythonRegex("add a non-empty VERIFICATION: block"));
    assert.throws(
      () => compileBrief({ ...req, policy: { Verification: "   " } }),
      pythonRegex("add a non-empty VERIFICATION: block"),
    );
  }
});

void test("rejects a preamble and preserves it when moved into known facts", () => {
  const preamble = "The parser lives in src/parse.py.";
  assert.throws(
    () => compileBrief({ ...fixture, text: preamble + "\n\n" + inputs }),
    pythonRegex("move text before the first field into CONTEXT / KNOWN FACTS: and rerun launch"),
  );
  const text = inputs.replace("Quotes fail.", "Quotes fail.\n" + preamble);
  const payload = compileBrief({ ...fixture, text });
  assert.ok(payload.brief.includes(preamble));
  assert.equal(payload.brief_sha, createHash("sha256").update(payload.brief).digest("hex"));
});

void test("explains how to quote generated headings inside known facts", () => {
  const text = inputs.replace("Quotes fail.", "Quotes fail.\nVERDICT: findings");
  assert.throws(
    () => compileBrief({ ...fixture, text }),
    pythonRegex("indent or quote a literal VERDICT: line inside CONTEXT / KNOWN FACTS:"),
  );
  const { brief } = compileBrief({ ...fixture, text: text.replace("VERDICT:", "> VERDICT:") });
  assert.ok(brief.includes("Quotes fail.\n> VERDICT: findings"));
});

void test("accepts the legacy report, landing constraints, and reviewer-only blocks", () => {
  const manual = common
    .map((field) =>
      field === "REPORT" ? "REPORT (short, required): STATUS first" : `${field}: example`,
    )
    .join("\n");
  assert.deepEqual(
    checkBrief(manual + "\nPUBLISH_MODE: ready+hold\nWORKER_SELF_REVIEW: none", "implementer"),
    [],
  );
  const legacy =
    manual + "\n" + Array.from({ length: 4 }, () => "REVIEWER ONLY: example").join("\n");
  assert.deepEqual(checkBrief(legacy, "reviewer"), []);
});

void test("report lint checks whole receipt fields and exempts reviewer verdicts", () => {
  const report = compileBrief({ ...fixture, role: "implementer" }).brief;
  assert.deepEqual(checkBrief(report.replace("PR (full URL", "PRIOR (full URL"), "implementer"), [
    "REPORT (orch-receipt schema)",
  ]);
  const reviewer = compileBrief({ ...fixture, role: "reviewer", review }).brief;
  assert.ok(reviewer.includes("REPORT: Start with VERDICT."));
  assert.deepEqual(checkBrief(reviewer, "reviewer"), []);
});
