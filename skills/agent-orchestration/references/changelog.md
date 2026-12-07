# Orchestrator changelog

## 0.66.0

- Infer the decision-only landing range from the fetched default branch and record clean delta reviews that resolve earlier findings in one call.
- Accept structured review reports and print follow-up recovery commands that clear stale entries or re-key them without dropping YAML comments.
- Normalize legacy forge follow-ups and board joins, and keep new completions separate from closed historical attempts.
- Emit worktree and forge CLI publication commands for cross-repository dispatches and store the target repository in dispatch receipts.

## 0.65.0

- Apply verified worker notices, milestones, and snapshot replays to managed items with durable event and successor dispatch receipts.
- Emit a current item and forge observation receipt at each managed batch boundary.
- Show valid choices, corrected command examples, and flag hints when CLI inputs are rejected.
- Report the assets file and provider field when a provider enum value is invalid.
- Record redacted gate holds and resolutions, and report per-gate counts and median waits with `history --gates`.
- Flag gates with a high manual-clear share in `retro-check` using `preferences.retro.gate_manual_clear_ratio` (default 0.3).
- Verify effective worker settings and active spend approvals after dispatch, including inline verification when recording a managed child.
- Record redacted dispatch outcomes and report missing harness evidence explicitly.
- Record cross-family range-diff reviews after a rebase with `review-round --rebase-from`.
- Print the range-diff recording command when `land-check` needs fresh review evidence after a rebase.

## 0.64.0

- Bind landing decisions to the live forge range, review evidence, and effective policy. Validate the receipt before queueing or merging.
- Reuse qualifying patch-equivalent review evidence after a rebase. A configured signal still needs trusted attestation for the current forge item and head.

## 0.63.5

- No orchestrator-facing changes.

## 0.63.4

- No orchestrator-facing changes.

## 0.63.3

- No orchestrator-facing changes.

## 0.63.2

- The skill entrypoint links to no-python.md for manual classification, tier and effort selection, the orchestrator ladder, escalation, failure-mode retries, review and landing, and plan reporting.
- Follow shorter command routes for quota recovery, supervision, review, Codex scheduling, and orchestrator launch. Apply scoped review requirements at landing and use nonempty discovery for launch.
- Read the final `ok:` line after an `orch.py status` update.
- When `land-check` offers an authorized review exception, ask the owner to record it after the repo’s approval process.

## 0.63.1

- No orchestrator-facing changes.

## 0.63.0

- Provider refusals (reworded retry, instance switch, family limit): see supervision.md under Failure-mode retries.
- Early implementer handbacks: see escalation.md under Triggers and command; ranking after repeated handbacks: see selection.md.
- Owner thread field in plans: see supervision.md under Durable orchestration state.

## 0.62.0

- Explicit service tier on every dispatch and resume: see harnesses.md under Service tier at dispatch.
- Fast usage without current approval in history and tick, plus provider default checks: see usage.md under Capture (Service tier and Approval).

## 0.61.0

- Time-only quota resets use preferences.quota_reset_timezone: see quota-errors.md under Reactive error parsing.
- Codex subagent rollouts keep their own identity during thread attribution: see usage.md under Capture (Window inference).

## 0.60.0

- Owner decisions and finished plans: see supervision.md under Owner decisions and Plan closure.
- Child progress relays and Release notices: see supervision.md under Completion notices and Skill updates.
- Operational facts and visible-change reports: see SKILL.md Step 7.
- Follow-up expiry: see fallbacks.md under Follow-up kinds and due rule.

## 0.59.0

<!-- Baseline for threads created before per-thread acknowledgements. -->
