# Briefs

## Compile and dispatch

Give each child one outcome. Set `brief_inputs` to a file relative to the launch spec.

```text
GOAL: <one outcome and its scope>
CONTEXT / KNOWN FACTS: <paths, size budget, constraints, decisions, and evidence>
VERIFICATION: <commands, expected results, and evidence to return>
```

Paste the [cross-repo workspace block](harnesses.md#cross-repository-dispatch) as `WORKSPACE:` when available. Give reviewers the raw diff or an evidence pack. Supply concrete commands in `VERIFICATION:` unless the repo's `Verification` policy supplies them. An authored block overrides the policy.

Run `orch.py launch SPEC` to generate the payload and selection receipt. For a preview, use `orch.py launch SPEC --print-brief --harness NAME`. A preview writes text on stdout and guidance on stderr. Generate the payload before dispatching and bind the observation with the printed `dispatch-check` command.

*Done when*: the selected harness receives the brief and its observation is bound to the receipt.

## Inputs and defaults

- **Runtime**: a prepared checkout (`scripts/worktree-setup.sh`) or a matching `orch-native` executable beside `orch.py` enables compile and lint. On a Python-only installation, set `brief` to a hand-written file.
- **Harness**: `--harness` overrides the spec's `harness`. A preview requires one of these inputs. Dispatch defaults to `t3` for JSON. `codex` adds the CLI command. Other harnesses receive text. `--out` overrides the default `<name>.payload.json` or `<name>.payload.txt`.
- **Scope**: `--ref` defaults to the title slug or orchestrator phase ref. Reuse the item ref for review history. `--head` defaults to checkout HEAD. Add finding details to the evidence pack when the ledger holds only counts. `--run-id` defaults to `auto` for dispatch. `--paths` defaults to an empty list. Pass normalized repo-relative globs for the receipt and concrete changed paths for [Review-skip](repo-policy.md#repository-path-globs).
- **Publish**: `--review-required` defaults to `yes`. Pass `no` after confirming the item may land without independent review. [Repo policy](repo-policy.md) and assets supply publication mode, commands, and defaults.
- **Phase and docs**: `--phase prepare|implement` supplies a staged boundary, omitted by default. The doc loop applies to agent-facing paths or repo instructions that call for it. With undeclared paths, it appears as a conditional. Use `--doc-review` or `--no-doc-review` to override.

## Hand-written briefs

Fill the common line and your role's line. Use `FIELD: value` on its own line. State the size budget in `CONTEXT / KNOWN FACTS` and add workspace, phase, or coordinator details when applicable.

- **All roles** — `GOAL`, `CONTEXT / KNOWN FACTS`, `VERIFICATION`, `OWNER_LANGUAGE`, `ACKS`, `SELECTION`, `SERVICE_TIER`, `CONSTRAINTS`, `WAITING`, `REPORT`, `IF BLOCKED`.
- **Implementer** — `PUBLISH_MODE`, `LANDING`, `WORKER_SELF_REVIEW`, and `SELF_REVIEW_CAP` for cheap or full self-review.
- **Orchestrator** — `PUBLISH_MODE` and `LANDING`.
- **Fix round** (implementer) — add `COUNTEREXAMPLES`: for each rule the reviewer prescribed, one test input that the rule gets wrong, from real input shapes and committed before or alongside the fix. See [fix rounds](review.md#re-reviews-and-evidence-packs).
- **Format rule** (any role that fixes URL or ref parsing, ids, or similar) — add `INPUT_SHAPES` first: an inventory of real inputs from the forges and trackers the skill already supports, gathered before the rule is chosen. Turn the inventory into gate stories under `tests/fixtures/gate-stories/`. A rule picked from one shape breaks the others.
- **Reviewer** — `REVIEWED HEAD`, `PRIOR FINDINGS`, `REVIEWED RANGES`, `REVIEW VERIFICATION`, `REVIEW FINDINGS`, `DELTA BLOCKING CLASSES`, `VERDICT`. Use the [review rules](review.md#re-reviews-and-evidence-packs).

Use `orch.py launch --check-brief FILE --brief-role ROLE` when the engine is available. The role defaults to a `ROLE:` block or is inferred from reviewer fields. Existing briefs can keep `REPORT (short, required):` with the landing directions in `CONSTRAINTS:` and the four `REVIEWER ONLY:` blocks.

In implementer and orchestrator `REPORT` fields, require the [handback receipt](escalation.md#receipt-format). Reviewers start their report with `VERDICT`.

*Done when*: each applicable field has a value and the brief preserves scope, policy, and independent review.

## Waiting

Use the child's [Wait entry](harnesses.md#harness-matrix) or one blocking command with a long timeout. Every poll is a full model turn that carries the whole conversation and spends quota. If a recheck is necessary, sleep at least 30 s between checks.

## Milestones and handback

For a worker on a non-notifying surface, use `--parent THREAD` to override the conversation ID inferred from the caller's harness. If the harness exposes no ID, supply it explicitly. For a hand-written brief, put the ID in `COORDINATOR:`. Have the child use the harness continuation tool at PR opening, landing or ejection, blockage, and completion.

Start the report with `STATUS: DONE|BLOCKED|INCOMPLETE|ESCALATE`. Include changes, verification evidence, PR or commit, and `## Obstacles / not verified`. End with the fenced [handback receipt](escalation.md#receipt-format). On `ESCALATE`, stop and report ASSESSMENT (rubric rescore), Goal, Findings, and Attempts. Follow [escalation](escalation.md) for the coordinator's response. File out-of-scope findings separately and link them from the PR.

## Acknowledgment

Resolve owner language and acknowledgment policy with `orch.py report`. From a child's report, relay to the user only the one-line summary. Keep evidence and obstacles in the PR or report.

## Self-review and doc review

The orchestrator owns independent review. For `cheap`, the worker runs tests and reads the diff. For `full`, use the review tools the harness allows, or review in-session when delegation is unavailable. For `none`, follow the brief's verification. If repo policy requires delegated review before publication and delegation is unavailable, publish with a hold and record the skipped review.

For agent-facing docs, apply the target repo's writing guide, or `writing-for-agents` when absent. Run review → fix → re-review with at most three passes. Report each pass and list remaining gaps in `## Obstacles / not verified`.
