# Orchestrator changelog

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
