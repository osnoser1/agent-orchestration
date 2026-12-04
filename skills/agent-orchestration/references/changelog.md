# Orchestrator changelog

## 0.63.0

- Provider refusals (reworded retry, instance switch, family limit): see supervision.md under Failure-mode retries.
- Early implementer handbacks: see escalation.md under Triggers and command; ranking after repeated handbacks: see selection.md.
- Owner thread field in plans: see supervision.md under Durable orchestration state.

## 0.60.0

- Owner decisions and finished plans: see supervision.md under Owner decisions and Plan closure.
- Child progress relays and Release notices: see supervision.md under Completion notices and Skill updates.
- Operational facts and visible-change reports: see SKILL.md Step 7.
- Follow-up expiry: see fallbacks.md under Follow-up kinds and due rule.

## 0.59.0

<!-- Baseline for threads created before per-thread acknowledgements. -->
