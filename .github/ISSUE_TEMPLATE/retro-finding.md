---
name: Retro finding
about: Report an orchestration issue discovered during a retrospective with a redacted evidence summary
title: "retro: <short summary>"
labels: ["retro-finding"]
---

## Category

Select one:
- [ ] Wrong model/effort choice
- [ ] Quota surprise
- [ ] Stalled child
- [ ] Brief gap
- [ ] Missing harness quirk
- [ ] Unrated model
- [ ] Other

## Observed problem

Describe what happened and how it diverged from expected orchestration behaviour.

## Evidence

Summarize the relevant ledger evidence in your own words. Exclude consumer repository names, links, refs, paths, raw ledger lines, prompts, code, secrets, and other private details.

## Proposed change

Describe the rule, script, template, or catalog adjustment that would prevent this next time.

## Generality

**Required.** How does this apply to a user with a different set of providers and subscriptions?

## Configurability

**Required.** Name each override key and its default, or explain why the behavior needs no override.

## Determinism

**Required.** Name the decision or check the script will compute and the judgment the docs will retain.

## Agent cost

**Required for a new check or gate** (otherwise `n/a`). Name the agent calls or decisions it adds and removes, and how it meets the "New `orch.py` checks and gates" rule in `AGENTS.md`.

## Files

<!-- List one repo-relative path per bullet. For example:
- `skills/agent-orchestration/catalog.yaml` — update the benchmark evidence
-->
