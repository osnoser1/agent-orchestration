# Quality escalation (`orch.py escalate`)

Reach this file when a role's work falls short (any trigger below).

## Triggers and command

Escalate any role (implementer, reviewer, or orchestrator) on any one trigger: `outcome: rework`; important review findings at the escalation threshold (`preferences.escalation.findings`, default 3; for the orchestrator, `unflagged` findings at `preferences.orchestrator.unflagged_findings`, counting only gaps in its own brief or plan, such as a missing requirement, a wrong design decision, or an unstated constraint or acceptance criterion, never implementation defects); or a child's [`STATUS: ESCALATE` handback](brief-template.md#milestones-and-handback).

On `STATUS: ESCALATE`, first rerun `orch.py classify` with the child's `ASSESSMENT` (keep your `coordination` score), so its `--complexity`/`--risk` raise the tier floor. Then run `python3 scripts/orch.py escalate --role <role> --ref <item> --current <provider:model@effort> --cause rework|findings|status --available <provider:model,...> [--findings N]`, adding `--complexity`/`--risk` for workers, `--implementer` for a reviewer, or `--coordination` for the orchestrator, and follow its `action:` line. A rung change logged by `escalate` includes the cause. When the line asks the user (unknown current score, emergency-only rung, or the orchestrator's provider switch on `rework` or `status`), rerun it after approval with `--approved --to <provider:model@effort>` to log the approved switch.

After the switch, log the new rung with `log --event select` (`references/improvement.md`; an orchestrator switching itself verifies and logs per `references/orchestrator.md`, Orchestrator's own quota, step 3) and re-review the change as a delta (`references/review.md`, Re-reviews).

Use a `--current` pair from discovery so the script can compare it against valid switch targets. If the pair has disappeared, run `select` with current discovery.

*Done when*: every trigger went through `orch.py escalate`, its `action:` line was followed, and any rung change has a recorded cause and delta re-review.

### Early implementer handback

Pass the adapter's raw text or JSON to `orch.py handback --ref <item> --report <file>`, or use `--report -` for stdin. Use the selection's repo and ref. Add `--expect-pr` when the brief required a PR.

Add `--candidates` with the pairs from selection to populate the escalation command. Bind each turn to its run ID using `orch.py log --event select --run-id <turn-id>` with the selection fields, or the [verified dispatch receipt](supervision.md#dispatch-receipt) with `--worker-run`. When the ledger cannot identify the turn, pass `--run-id` to `handback`; add `--effective` if the selection lacks the observed rung or it changed.

When you confirm that a design decision blocked a `STATUS: BLOCKED` turn, add `--design-block` when recording the report. This records `blocked-design`.

Follow the final `action:`. Verify detected delivery when the header is missing. Ask the child for delivery when `DONE` lacks evidence for an expected PR. For a blocked report, read the indicated line, resolve the blocker as needed, then continue or use the printed escalation command. Use the continuation's distinct run ID on the next report. Set `preferences.handback.auto_classify: false` to print the recording command for manual execution (default `true` records incomplete and blocked reports automatically when the receipt is unambiguous).

*Done when*: delivery evidence has gone to verification, a missing delivery has been requested, the completed result has been reviewed, or the handback is recorded and its continuation, escalation, or design decision is routed.

### Early handback counts

Attribution and recurrence use `preferences.select.early_handback_window_hours` (default `24`). The recurrence threshold uses `preferences.select.early_handback_limit` (default `2`, `0` disables the threshold). Plain `BLOCKED` and `INCOMPLETE` count as early handbacks. Set `preferences.select.count_design_blocks: true` to include confirmed design blocks (default `false`).

- `select` counts distinct turns per rung across tasks to rank rung reliability.
- `handback` and `escalate --cause status` count distinct turns on the current rung for the same repo and ref to guide retries. An `advisory:` names the rung and its across-task count when that count meets the demotion threshold.

## Rules without Python

Manual escalation is covered in the no-Python workflow named in the skill entrypoint.
