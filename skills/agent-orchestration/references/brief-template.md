# Briefs

## Compile and dispatch

Give each child one outcome. In the launch spec, set `brief_inputs` to a file relative to the spec and write three blocks.

```text
GOAL: <one outcome and its scope>
CONTEXT / KNOWN FACTS: <paths, constraints, decisions, and evidence>
VERIFICATION: <exact commands, expected results, and evidence to return>
```

Give reviewers the raw diff or an evidence pack so judgments stay independent. For user-visible choices, name the design checkpoint. Keep the agreed size and dependency limits with the known facts.

Run `orch.py launch SPEC --print-brief` for text on stdout and dispatch instructions on stderr. Run `orch.py launch SPEC` to write the payload instead. Follow the printed action once and bind the resulting observation with `dispatch-check`.

*Done when*: the selected harness receives the brief and the launch observation is bound to the selection receipt.

## Inputs and defaults

- **Runtime**: prepare the checkout with `scripts/worktree-setup.sh` for compilation and lint. Use the existing `brief` spec key for a hand-written brief on a Python-only installation.
- **Harness**: `--harness t3` defaults to the T3 JSON payload. `--harness codex` adds the CLI command to JSON. Other values write text and use the named child's [Wait entry](harnesses.md#harness-matrix) or a blocking wait when the harness has no entry. `--out` overrides the default `<spec>.payload.json` or `<spec>.payload.txt` (replace the launch-spec suffix). `--print-brief` prints text for every harness instead.
- **Scope**: `--ref` defaults to the title slug or generated orchestrator phase ref. Supply the existing item ref to reuse review history. Add finding details to the evidence pack when the ledger holds only counts. `--head` defaults to the target checkout's HEAD for reviewers. `--run-id` defaults to `auto` for the selection receipt. `--paths` defaults to an empty list and records declared globs with the brief digest. For Review-skip, pass concrete changed paths as documented in [repo policy](repo-policy.md#repository-path-globs).
- **Publication**: `--review-required` defaults to `yes`. Use `no` only after confirming the item may land without independent review. [Repo policy](repo-policy.md) controls publication mode, landing, skills, checkpoints, and review options. Assets supply the existing owner language, acknowledgment, and self-review defaults.
- **Exceptions**: `--phase prepare|implement` adds a staged boundary, omitted by default. Doc review is included for declared agent-facing paths. Override with `--doc-review` or `--no-doc-review` when scope differs from the path declaration.

## Hand-written briefs

Use `orch.py launch --check-brief FILE --brief-role ROLE` before sending a hand-written brief. The role defaults to a `ROLE:` block or is inferred from reviewer fields. Follow the action on missing fields. Use `CONSTRAINTS` for your approval or scope boundaries and `WAITING` for the child's harness.

Every poll is a full model turn that carries the whole conversation and spends quota. If a recheck is necessary, sleep at least 30 s between checks.

*Done when*: lint passes and the brief preserves repo policy, scope and independent review.

## Acknowledgment

Resolve owner language and acknowledgment policy with `orch.py report`. From a child's report, relay to the user only the one-line summary. Keep evidence and obstacles in the PR or report.

## Self-review and doc review

The orchestrator owns independent review. Workers use tests and a diff read for `cheap` self-review. A worker may launch a reviewer only when the brief explicitly sets `full`. If launching is unavailable, perform that review in-session. `none` adds no self-review beyond required verification.

For agent-facing docs, apply the target repo's writing guide, or `writing-for-agents` when absent. Run review → fix → re-review with at most three passes. Report the passes and list remaining gaps in `## Obstacles / not verified`.
