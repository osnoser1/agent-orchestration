# Quality escalation (`orch.py escalate`)

Reach this file when a role's work falls short (any trigger below).

## Triggers and command

Escalate any role (implementer, reviewer, or orchestrator) on any one trigger: `outcome: rework`; important review findings at the escalation threshold (`preferences.escalation.findings`, default 3; for the orchestrator, `unflagged` findings at `preferences.orchestrator.unflagged_findings`, counting only gaps in its own brief or plan, such as a missing requirement, a wrong design decision, or an unstated constraint or acceptance criterion, never implementation defects); or a child's [`STATUS: ESCALATE` handback](brief-template.md#milestones-and-handback).

On `STATUS: ESCALATE`, first rerun `orch.py classify` with the child's `ASSESSMENT` (keep your `coordination` score), so its `--complexity`/`--risk` raise the tier floor. Then run `python3 scripts/orch.py escalate --role <role> --ref <item> --current <provider:model@effort> --cause rework|findings|status --available <provider:model,...> [--findings N]`, adding `--complexity`/`--risk` for workers, `--implementer` for a reviewer, or `--coordination` for the orchestrator, and follow its `action:` line. A rung change logged by `escalate` includes the cause. When the line asks for approval (unknown current score, emergency-only rung, or the orchestrator's provider switch on `rework` or `status`), rerun it after approval with `--approved --to <provider:model@effort>` to log the approved switch. For an emergency rung, ensure `preferences.approved_emergency` has an active grant first, then verify the switch with `dispatch-check --selection` using the printed ID.

After the switch, log the new rung with `log --event select` (`references/improvement.md`; an orchestrator switching itself verifies and logs per `references/orchestrator.md`, Orchestrator's own quota, step 3) and re-review the change as a delta (`references/review.md`, Re-reviews).

Use a `--current` pair from discovery so the script can compare it against valid switch targets. If the pair has disappeared, run `select` with current discovery.

*Done when*: every trigger went through `orch.py escalate`, its `action:` line was followed, and any rung change has a recorded cause and delta re-review.

### Early implementer handback

Pass the adapter's raw text or JSON to `orch.py handback --ref <item> --report <file>`, or use `--report -` for stdin. Use the selection's repo and ref. Add `--expect-pr` when the brief required a PR and `--receipt FILE` for a shared JSON sidecar.

Add `--candidates` with the pairs from selection to populate the escalation command. Bind each turn to its run ID using `orch.py log --event select --run-id <turn-id>` with the selection fields, or the [verified dispatch receipt](supervision.md#dispatch-receipt) with `--worker-run`. When the ledger cannot identify the turn, pass `--run-id` to `handback`; add `--effective` if the selection lacks the observed rung or it changed.

When you confirm that a design decision blocked a `STATUS: BLOCKED` turn, add `--design-block` when recording the report. This records `blocked-design`.

Follow the final `action:`. A verified head identifies the revision. Verify the self-reported checks and scope before applying completion. For blocked work, use the receipt obstacles or the legacy report line to decide whether to continue or escalate. Use the continuation's distinct run ID on the next report.

When `receipt action:` asks for a block, request it and rerun handback. The legacy STATUS action still routes the report. An absent engine prints a note and uses that same route. For `DONE` without delivery evidence for an expected PR, request the delivery.

Set `preferences.handback.auto_classify: false` to print the recording command for manual execution. By default, the command records unambiguously attributed incomplete and blocked reports.

*Done when*: delivery evidence has gone to verification, a missing delivery has been requested, the completed result has been reviewed, or the handback is recorded and its continuation, escalation, or design decision is routed.

### Receipt format

End the report with one fenced `orch-receipt` block containing a JSON object with these fields:

| Field | Value |
| --- | --- |
| `STATUS` | `DONE`, `BLOCKED`, `INCOMPLETE`, or `ESCALATE`, matching the first line |
| `PR` | Full PR URL, which requires a commit SHA in `HEAD`, or `null` |
| `HEAD` | Full lowercase commit SHA or `null` when there is no commit to verify |
| `CHECKS` | Check state as a string |
| `OBSTACLES` | Array of strings |
| `VERIFICATION` | Array of objects with `command` (string) and `exit_code` (integer) |
| `SUMMARY` | String of up to eight lines |

Paste the block into the report. To submit a saved JSON object, pass it explicitly with `--receipt FILE`. The report and sidecar each have a 16 MiB limit. Keep secrets out of receipt fields.

Use the PR URL as `--ref` to identify a PR directly. A short ref such as `#943` is ambiguous between an issue and a PR. For an item ref, handback uses a PR already recorded for the item when available. If the item points to the wrong PR, rerun with the intended PR URL as `--ref` to verify that PR directly.

For GitHub delivery, handback checks the current PR head and requires an open PR for `DONE`. For other forges or commit-only work, pass the worker checkout with `--repo-dir` to verify its current `HEAD`. A bound item can still report `BLOCKED`, `ESCALATE`, or `INCOMPLETE` with `PR: null`.

### Archived reports and fallback

Run `orch.py handback --ref ITEM --query summary` or `--query errors` with the same repo and ledger. Add `--run-id` to select a specific turn. The errors query returns obstacles and verification commands with nonzero exit codes. Both modes verify the archived bytes and print one UTF-8 JSON line. The budget defaults to 1280 bytes including the newline. Override `preferences.handback.summary_bytes` with an integer from 256 through 65536. `omitted` counts entries dropped to fit.

The ledger's `handback-receipt` row retains the report pointer and any sidecar pointer for each submitted receipt. Each full-stream pointer has `path` (absolute file path), `mode` (octal string, `"0600"`), and `sha256` (64 lowercase hex digits of SHA-256 over the original bytes). The sibling `<ledger>.receipts` directory uses mode `0700`.

When the block is missing, `orch.py digest --from codex --input ROLLOUT.jsonl` reads the final answer from a turn ending in `task_complete`. `orch.py digest --from t3 --run-id ID [--state-db FILE]` reads the terminal run's last completed assistant message directly under its root turn in the read-only state database (default `~/.t3/userdata/statev2.sqlite`). Both print just the receipt JSON. An older report yields only its explicit leading status and delivery fields, with empty narrative fields. Pass the JSON to `handback --receipt FILE` with the original report for head verification. If the source lacks a terminal report, request a receipt from the worker.

*Done when*: the handback action routes the result or asks for corrected evidence.

### Early handback counts

Attribution and recurrence use `preferences.select.early_handback_window_hours` (default `24`). The recurrence threshold uses `preferences.select.early_handback_limit` (default `2`, `0` disables the threshold). Plain `BLOCKED` and `INCOMPLETE` count as early handbacks. Set `preferences.select.count_design_blocks: true` to include confirmed design blocks (default `false`).

- `select` counts distinct turns per rung across tasks to rank rung reliability.
- `handback` and `escalate --cause status` count distinct turns on the current rung for the same repo and ref to guide retries. An `advisory:` names the rung and its across-task count when that count meets the demotion threshold.

## Rules without Python

Manual escalation is covered in the no-Python workflow named in the skill entrypoint.
