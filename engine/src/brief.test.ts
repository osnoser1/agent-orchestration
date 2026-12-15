import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import { test } from "node:test";

import { checkBrief, compileBrief } from "./brief.ts";
import { pythonRegex } from "./parity/regex.ts";

const inputs =
  "GOAL: Fix the parser.\nCONTEXT / KNOWN FACTS: Quotes fail.\nVERIFICATION: Run parser tests.";
const harnesses = JSON.parse(
  readFileSync(new URL("../../tools/harnesses.json", import.meta.url), "utf8"),
) as string[];
const waitTable = readFileSync(
  new URL("../../skills/agent-orchestration/references/harnesses.md", import.meta.url),
  "utf8",
);
const fixture: Parameters<typeof compileBrief>[0] = {
  mode: "compile",
  text: inputs,
  role: "implementer",
  header: ["SERVICE_TIER: default", "OWNER_LANGUAGE: es"],
  selection: "pool-a:engine-a@high",
  waitTable,
  harnesses,
  harness: "t3",
  acks: false,
  ref: "EX-23",
  paths: [],
  reviewRequired: true,
  policy: {},
};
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
  for (const pruned of ["PHASE:", "DOC REVIEW:", "REVIEWED HEAD:"])
    assert.ok(!brief.includes(pruned));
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
    pythonRegex("move PUBLISH_MODE"),
  );
  assert.throws(
    () => compileBrief({ ...fixture, text: "GOAL: x\n```\nCONTEXT / KNOWN FACTS: sample\n```" }),
    pythonRegex("add a non-empty CONTEXT"),
  );
});
