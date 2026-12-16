---
name: agent-orchestration
description: Orchestrate coding work across subagents and models by complexity, risk, and provider quota. Use when delegating multi-step work, choosing a model or effort, or when a provider hits a quota limit.
license: MIT
compatibility: Any harness with subagents. Optional helper script requires Python 3.10+ (stdlib only).
metadata:
  version: "0.102.2"
---

# Agent orchestration

Act as the **orchestrator** and keep your own spend low: handle cheap checks yourself (a small diff, one key test) and delegate expensive work (implementation, deep research, large-diff summaries, review, and reading screenshots or large diffs, keeping only the verdict: `references/verification.md`).

Use only models exposed by the current harness. If Python cannot run, use [the manual workflow](references/no-python.md).
- `~/.config/agent-orchestration/assets.yaml` (or `$AGENT_ORCHESTRATION_ASSETS`): per-user providers, quota status, preferences, and policy (`assets/assets.example.yaml`). When missing, proceed with defaults (`references/selection.md`), note it in one line, and offer to create it (`scripts/orch.py probe --init`).

Every `scripts/orch.py` command ends with one decision line (`action:`, `ok:`, or `error:`): follow it.

## 1. Discover (once per conversation)
List available `provider:model` pairs with your harness's discovery (`references/harnesses.md`) and intersect them with the catalog. Run `scripts/orch.py policy` (on `error:`, use defaults and tell the user once; `references/repo-policy.md`), `scripts/orch.py probe --available <pairs>` (quota, expired lockouts, `followups`: `references/fallbacks.md`), and `scripts/orch.py check --available <provider:model,...>` (notes what this harness does not offer). Research any required model missing from the catalog or `rating: unrated` once (`references/research-unrated.md`).

*Done when*: every available `provider:model` pair is mapped to the catalog, repo policy (if present) is loaded, quota status and follow-ups are checked (or noted unverified), and any needed unrated model is recorded once.

## 2. Classify
Score the rubric in `references/selection.md` and run `scripts/orch.py classify` (repo `High risk:` triggers set `consequences: 2`). Decide the [delegation surface](references/harnesses.md#delegation-surface). Pass `--ui` for UI/UX work and `--prefer-family <family>` for a matching repo `Models:` preference. Record tool needs. Order backlog work with `scripts/orch.py backlog --repo NAME` ([batching](references/supervision.md#conflict-aware-batching)).

*Done when*: rubric (plus coordination score when an orchestrator conversation is planned), complexity, risk, tier, strength/family, tools, surface, and batch order are stated before model selection.

## 3. Choose model + effort
Run `scripts/orch.py select` (`--role implementer|reviewer|orchestrator`) with `--run-id auto --ref <item>` for a dispatch and follow its final `action:` line. Models a plan names ahead are tentative: run this step for each role when its step starts, after a fresh `probe`. Branches: unavailable preferred or tier-meeting model → `references/fallbacks.md`; hold or step queue → `references/supervision.md` (Deferred launch); reviewer → `references/review.md`; orchestrator → `references/orchestrator.md`. Apply model `quirks` (`catalog.yaml`, `references/harnesses.md`) and clear any Step 7 gate before dispatch. Bind the [selection receipt](references/harnesses.md#verify-dispatch) after dispatch.

*Done when*: a primary `provider / model @ effort` (or staged Phase 1 + Phase 2 target), delegation surface, and (for reviewed work) a reviewer from `references/review.md` are selected at step start (held only when `select` says hold or ask, or the user holds work) with quirks noted and a receipt recorded for the dispatch.

## 4. Brief
Orchestrators: [route implementation before editing](references/orchestrator.md#route-implementation).

Give each worker one outcome. [Compile the brief](references/brief-template.md#compile-and-dispatch) when the engine is available, or use the [hand-written fields](references/brief-template.md#hand-written-briefs). Dispatch with the selected instance, model, effort, and service tier. [Verify dispatch](references/harnesses.md#verify-dispatch) from the harness response and follow the action. Retro briefs follow the [dispatch and landing lanes](references/improvement.md#friction-and-the-retro-loop). Persist staged or multi-item state and supervise non-notifying children (`references/supervision.md`). [Completion notices](references/supervision.md#completion-notices): act in the same turn.

*Done when*: all applicable brief fields are filled, the dispatch decision is applied and any missing evidence is recorded, staged and multi-item state persists locally, and every non-notifying child has active supervision.

## 5. Quality gates
Each gate's rules live in `references/verification.md` unless named otherwise.
1. **Red→green evidence**: require failing repro/test output before the fix and passing output after, scaled to the user's and repo's evidence priorities.
2. **Design checkpoints**: for user-visible taste decisions, apply the checkpoint gate.
3. **Independent review**: run `scripts/orch.py scope`, then select a fresh-context reviewer for the diff or **evidence pack** (`references/review.md`); agent-facing docs, including your own edits, get the doc review loop. Send fixes to the implementing child via the harness's continue mechanism (`references/harnesses.md`). On `rework`, important findings at the escalation threshold, or a child's `STATUS: ESCALATE`, run `scripts/orch.py escalate` and follow its `action:` line (`references/escalation.md`).
4. **Final check before landing**: run the [pre-landing checklist](references/verification.md#final-check-before-landing-step-54), including its `land-check` decision. For production targets, use the [production gate](references/orchestrator.md#production-changes).
5. **Land**: follow repo policy `Land:` (`references/repo-policy.md`) or documented process (`AGENTS.md`/`CLAUDE.md`), within the [retro issue’s landing lane](references/improvement.md#friction-and-the-retro-loop); advance any dependent batch waiting on these paths, and wind down the supervision loop when the batch finishes (`references/supervision.md`).
6. **Log outcome**: append completion (`ok|failed|quota|stall|rework` + findings count) to the decision ledger (`scripts/orch.py log`, `references/improvement.md`), and [log friction](references/improvement.md#friction-and-the-retro-loop).
7. **Retro check**: follow retro advisories from `land-check` and `item` (`references/improvement.md`).

*Done when*: proportional red→green evidence and any taste checkpoints are approved, review findings are resolved, the pre-landing checklist passes, the change lands (or, under `hold`, waits ready for its own owner authorization), dependent batches or supervision wind-down run, the outcome and friction are logged, and retro advisories are followed.

## 6. Quota and failure handling
- **Quota error**: run `scripts/orch.py exhaust` with selection arguments (reset parsing and scope in `references/quota-errors.md`), log `--outcome quota`, and follow its `action:` line through the recovery order in `references/harnesses.md`. For this conversation, use [self-recovery](references/orchestrator.md#orchestrators-own-quota).
- **Known infrastructure failures or unstarted PR checks**: apply the [infra retry or merge-state check](references/verification.md#known-infrastructure-failures-and-unstarted-pr-checks).
- **Implementer handbacks**: run `scripts/orch.py handback` on the final report ([receipt and routing](references/escalation.md#early-implementer-handback)).
- **Other child failures**: follow [failure-mode retries](references/supervision.md#failure-mode-retries).
- **Harness quirks or stalls**: follow the harness row in `references/harnesses.md`, `quirks` in `catalog.yaml`, and the supervision loop; log `stall` outcomes to the ledger.
- **Friction**: `failure` logs its own `friction`. Log other failures via `references/improvement.md`.
- **Manual fallback**: when the user reports facts probes cannot see (plan cancelled, renewal date, manual reset, preferences), update assets per `references/assets-updates.md`.

*Done when*: exhausted scopes carry reset times in assets, expired lockouts clear, failures follow retry/rerun and merge-state rules, any quota or reviewer hold passes `scripts/orch.py defer`, interrupted or staged work switches in place or schedules a `resume` wakeup, and outcomes are logged.

## 7. Decide, ask, report
Execute routine choices yourself: in-place model switches, staged Phase 1 launches and phase-boundary switches, same-conversation scheduled resumes, supervision checks, single reruns of known infrastructure failures, delegated design checkpoints (`design_checkpoints: delegate`), and a dispatch from a `low` or `preserve` pool. Waiting for a preferred model to renew is not by itself a reason to hold or to ask. Follow the selection action, including a short-reset queue for just that step. Before deferring an item, asking whether to wait, or announcing a stop over quota or reviewer family, run `scripts/orch.py defer` and follow its `action:` line. Follow a manual-reset request from the action line of `select` or `exhaust` (`references/assets-updates.md`). Ask the user once before destructive or irreversible actions, publishing, spending emergency models/efforts outside the active grants in [approval windows](references/assets-updates.md), spending pay-per-use APIs under `preferences.pay_per_use: ask` (under `never`, keep them excluded), opening a new top-level conversation when `preferences.new_conversations: ask`, proceeding when `preferences.ui_fallback: ask`, approving a taste checkpoint when `preferences.design_checkpoints: ask` (default), or resolving ambiguity that changes the outcome. For a child with `Reports to` in its plan, ask its coordinator instead and follow the non-blocking default in the action line. [Log owner corrections](references/improvement.md#friction-and-the-retro-loop).

**Reporting to the user** uses one line per event to say what finished, what is next, and what the user must decide. Use `OWNER_LANGUAGE` for all owner-facing text, including interim notes, and restate it after compaction or handoff. Run `scripts/orch.py report --event <id> --kind <kind>` and follow its `action:` line. Apply the [acknowledgment rule](references/brief-template.md) when reporting. Name each change, then its PR or issue number. For user-visible copy or behavior, give its surface, trigger, and any relevant limits on effects such as blocking, navigation, or forced updates. Use `orch.py history` for model questions and `orch.py board` for open work and owner decisions. Keep model details in the report unless the owner asks or needs them to decide.

**Owner decisions**. [Persist an indefinite pause](references/supervision.md#owner-pause). [Record and route answers](references/supervision.md#owner-decisions) from any thread in the same turn. Check before re-asking.

Update your plan with `orch.py item` at each state change. Apply [lifecycle events](references/supervision.md#completion-notices) and collect the batch receipt. Run or schedule [tick](references/supervision.md#supervision-loop).

Operational facts: document project, infrastructure, and procedure facts another agent needs in the repo in the same turn. Link them from `AGENTS.md` or the runbook index. Use private memory for owner preferences and pointers. If a memory names a host, service, window, or procedure, check the repo docs and open a docs PR for any missing facts.

Phase boundary: run `orch.py board --mine <your-thread-id>` and follow its `action:` line, including [version acknowledgements](references/supervision.md#skill-updates).

*Done when*: routine decisions are reported one line each and every listed high-impact or taste gate waits for one explicit approval.
