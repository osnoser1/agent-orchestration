# Quality escalation (`orch.py escalate`)

Reach this file when a role's work falls short (any trigger below).

## Triggers and command

Escalate any role (implementer, reviewer, or orchestrator) on any one trigger: `outcome: rework`; important review findings at the escalation threshold (`preferences.escalation.findings`, default 3; for the orchestrator, `unflagged` findings at `preferences.orchestrator.unflagged_findings`, counting only gaps in its own brief or plan, such as a missing requirement, a wrong design decision, or an unstated constraint or acceptance criterion, never implementation defects); or a child's `STATUS: ESCALATE` (`references/brief-template.md`).

On `STATUS: ESCALATE`, first rerun `orch.py classify` with the child's `ASSESSMENT` (keep your `coordination` score), so its `--complexity`/`--risk` raise the tier floor. Then run `python3 scripts/orch.py escalate --role <role> --ref <item> --current <provider:model@effort> --cause rework|findings|status --available <provider:model,...> [--findings N]`, adding `--complexity`/`--risk` for workers, `--implementer` for a reviewer, or `--coordination` for the orchestrator, and follow its `action:` line. A rung change logged by `escalate` includes the cause. When the line asks the user (unknown current score, emergency-only rung, or the orchestrator's provider switch on `rework` or `status`), rerun it after approval with `--approved --to <provider:model@effort>` to log the approved switch.

After the switch, log the new rung with `log --event select` (`references/improvement.md`; an orchestrator switching itself verifies and logs per `references/orchestrator.md`, Orchestrator's own quota, step 3) and re-review the change as a delta (`references/review.md`, Re-reviews).

**Early implementer handback**. When an implementer ends without delivering the required result or reporting an error, run `orch.py log --event complete --role implementer --outcome incomplete --ref <item> --run-id <run-id>`. Pass `--effective <provider:model@effort>` when the recorded selection lacks the actual rung or it changed. Run `escalate --cause status` and follow its `action:` line. If the continuation also ends early, use its distinct turn ID as the next `--run-id`.

Use a `--current` pair from discovery so the script can compare it against valid switch targets. If the pair has disappeared, run `select` with current discovery.

*Done when*: every trigger went through `orch.py escalate`, its `action:` line was followed, and any rung change has a recorded cause and delta re-review.

## Rules without Python

Manual escalation is covered in the no-Python workflow named in the skill entrypoint.
