# Orchestration without Python

Use this reference when Python cannot run. Apply the approval gates in [SKILL.md](../SKILL.md#7-decide-ask-report) and use the active [harness](harnesses.md#harness-matrix) for discovery, dispatch, and wakeups.

## Discover and classify

Read `.agents/orchestration.md` or the repo's `AGENTS.md` orchestration section for policy. Use the [policy contract](repo-policy.md#contract) and user assets. For a confirmed account reset, set `status: ok` and clear its lockout fields. Combine the shared catalog with any local catalog overlay beside the user’s assets. Apply defaults if assets are missing. Choose the delegation surface using the [surface settings](repo-policy.md#surface-settings) and the conversation authorization gate.

Score the [classification rubric](selection.md#classification-rubric-orchpy-classify) and map the scores:

- **Complexity** from `C = size + uncertainty + deps + verification`: `0–1` `trivial`, `2–3` `standard`, `4–6` `hard`, `7–8` `frontier`.
- **Risk** from `consequences`: `0` `low`, `1` `medium`, `2` `high`.
- **Orchestrator tier** from `coordination` via `preferences.orchestrator.tiers` (default `0 → T1`, `1 → T2`, `2 → T3`).

## Required tier (complexity × risk)

Tiers are Artificial Analysis Intelligence Index floors (higher = smarter) from `catalog.yaml` merged with `catalog.local.yaml` next to `assets.yaml`. Override defaults in `assets.yaml` under `preferences.tier_floors`.

| Complexity \ Risk | low | medium | high |
|---|---|---|---|
| trivial (mechanical edit, rename, format, lookup) | T1 (≥20) | T1 | T2 |
| standard (one feature or bugfix in known code) | T2 (≥40) | T2 | T3 |
| hard (cross-module, unclear cause, migrations) | T3 (≥50) | T3 | T4 |
| frontier (architecture, security, novel debugging) | T4 (≥57) | T4 | T4 + strongest review |

## Worker filtering and effort

Restrict rated efforts to `providers[].efforts` when set; otherwise use all catalog-rated efforts. Skip an instance when its catalog-rated efforts reach the tier but its offered efforts do not; otherwise retain the usual below-tier fallback within the offered set. Evaluate rated efforts in order (`none < low < medium < high < xhigh < max < ultra`). An active `preferences.approved_emergency` grant for `model-id@effort` unlocks that effort on an eligible model. A `model-id` or `provider-id:*` grant also admits matching emergency-cost models and their efforts. Apply the tier floor, effort knee, and role cap to each eligible effort. See [approval windows](assets-updates.md#approval-windows) for expiry.
1. Pick the lowest rated effort whose score meets the tier floor.
2. **Effort knee**: if stepping down to the immediately lower rated effort drops the score by `<3` points and the lower score still meets the tier floor, take that lower effort once.
3. **Missing efforts**: evaluate only rated efforts during selection. When no rated effort meets the floor and higher non-emergency efforts are missing, skip the model and note those efforts for one-time research (`references/research-unrated.md`).

1. **Filter** (in this exact order):
   1. Exclude providers with `pay_per_use: true` or provider `policy: avoid`, and models in any group with `policy: avoid`. Group policies add to provider and other matching group restrictions; use the most restrictive policy.
   2. Exclude providers with `status: exhausted`, and models whose quota group has `status: exhausted`. Providers without `groups` use provider-level status alone.
   3. Exclude models missing from the catalog (note for one-time research). Offers inferred from the suffix of a vendor-qualified ID require a provider entry in `assets.yaml`. Direct catalog matches on unlisted providers use `status: ok` and `policy: normal`.
   4. Require an active model or provider approval for `cost: emergency`.
   5. Exclude models with `rating: unrated` (note for one-time research).
   6. Exclude models whose eligible rated efforts fall below the tier floor.
2. **Rank** remaining candidates. For implementers, move a rung that meets the [early handback threshold](escalation.md#early-handback-counts) across tasks after eligible rungs without repeated handbacks. Group by exact provider instance, catalog model, and effort. Within each group, rank by:
   1. **Preferred strength/family (implementer)**. `--ui` ranks `ui-ux-review` strengths first. `--prefer-family <family>` sets a task-specific family, including repo `Models:` preferences. For non-UI work without that flag, `preferences.implementer_family` ranks a catalog family first among usable, tier-meeting offers. It defaults to `null` (pool ranking). When the configured family has no eligible offer, proceed with the best eligible offer.
   2. **Quota health**: on T3+ work, `low` lowers rank. Over pace also lowers rank for `normal` and `preserve` pools. `manual_reset: true` skips both ranking penalties.
   3. **Weak score**: on T3+ work, a model with `confidence: low` or a best eligible rated score within the role's max effort less than 3 points above the tier floor sorts after the others; it stays a candidate.
   4. **Policy**: `ending` > `spend-first` > `normal` > `preserve`.
   5. **Sooner reset/renewal**: earliest future timestamp from `renews` (when `policy: ending`) or the model group's `resets_at` (when present) / provider `resets_at` / `resets` / `renews` (ISO time, date-only as end of day, or cadence `5h`/`daily`/`weekly`/`monthly`).
   6. **Measured cost (implementer)**: among rungs with at least `preferences.select.measured_cost.min_items` finished items (default `5`) at this complexity in the last `preferences.select.measured_cost.window_days` days (default `30`), compare review rounds per item, rework rate, then escalations per item. Set `preferences.select.measured_cost.enabled: false` to disable (default `true`). Rungs without enough history retain their existing positions.
   7. **Lower cost class**: `cheap` < `normal` < `expensive` < `emergency`.
   8. **Lower effort** in the order above, then lower score.
   9. **Direct catalog match** breaks a tie between offers for the same model in one provider pool. Discovery order breaks ties across pools.

**Calibration**: apply the ranking above in manual mode. Use [implementer calibration](selection.md#implementer-calibration) when the script is available.

**Pace and short resets**: use a [quota reading](assets-updates.md) from the current window with its reset still ahead. Count a `monthly` window from the same date in the previous month, capped at its last day. Over pace means at least 25% used and usage greater than 1.5 times the percentage elapsed. For a short quota reset, remaining offers must be same-family `preserve` pools that are over pace or lack pace data; the renewing offer must meet the same tier and constraints. A sampled window requires a `spend-first` renewing pool and over-pace remaining offers. A confirmed quota error counts for any policy without a matching sample. Queue only if all confirmed limits clear within 90 minutes. Retry two minutes after the last blocking reset.

*Done when*: the candidate meets the required tier and approvals, or one fallback applies.

### Preferred-model and below-tier fallback

If a preferred offer is exhausted, apply `preferences.ui_fallback` (default `proceed`): proceed provisionally and record its follow-up, defer, or ask once. If the preferred model is absent from discovery, use the best eligible offer. When every tier-meeting offer is exhausted, apply `preferences.below_tier` (default `stage`) and use the [Phase 1 and Phase 2 boundary](fallbacks.md#below-tier-handling-preferencesbelow_tier-and-follow-ups). For `wait`, record a resume for the required tier. For `proceed`, mark the work provisional and retain a tier-meeting review follow-up.

### Follow-up records

Add entries under top-level `followups` in [assets](../assets/assets.example.yaml), using the same `ref` for the work item. For deferred launch or quota recovery, use `kind: resume` and set `needs` to the required offer. Set `after` to the scheduled retry time with a UTC offset if known. Set `on_recovery: true` for a quota lockout that may clear early. Before resuming, confirm current discovery contains a usable offer matching `needs`, and honor `after` for scheduled deferrals. Keep one resume per ref and remove it after verifying that it started.

### Service tier

Use `default` for standard routing. Use `fast` for standing owner approval, or `fast-when-approved` while a matching grant in `preferences.approved_fast` is active. Match the grant to the canonical provider pool and verify its [expiry](assets-updates.md#approval-windows). A reset-based grant needs a recorded deadline. If the grant is missing, pending, expired, or unverifiable, use the standard tier. Pass and verify the tier per [harness](harnesses.md#service-tier-at-dispatch). Apply temporary fast grants per dispatch, keeping the persistent provider setting at standard.

### Reviewer selection

Take the implementer's tier and raise it one tier at high risk (capped at T4). Run the review in a fresh context (never an implementer run). In order: different family meeting the tier, different model of the same family meeting the tier, then author's model in a fresh context meeting the tier. On high risk under `below_tier: stage`, hold for a reviewer only when no candidate across those three steps meets the tier; otherwise fall through to below tier in the same three-step order. Count a local catalog entry as a different same-family model only when the user set `review_distinct: true` on it and its ID, name, and aliases are plain; a local replacement of a bundled entry stays confirmed unless routed. A routed value contains `:` or `/`, or starts with a dotted prefix such as `us.`. Treat ambiguous identities and coordinator models as ineligible. For provisional high-risk work check the [harness review requirement](harness-settings.md#review-requirement) before landing.

## Orchestrator ladder

- **Tier and stops**: `coordination` maps through `preferences.orchestrator.tiers` (default `0 → T1`, `1 → T2`, `2 → T3`). When every tier-meeting model is exhausted, hold until renewal instead of staging below tier, recording a provider-scoped `resume` follow-up (`provider:<id>/<group>/<tier>` when every exhausted candidate shares one quota group, else `provider:<id>/<model-id>` of the earliest reset).
- **Filters and effort cap**: apply the [worker filters](#worker-filtering-and-effort), exclude models marked `coordinator: true` in `catalog.yaml` (adds a second coordinator under yours), and cap efforts at `preferences.orchestrator.max_effort` (default `high`, maximum `high`). The effort cap `high` applies only to the orchestrator role; workers keep the normal effort rules (e.g., an implementer may need `xhigh`).
- **Start rung**: rank remaining candidates with the worker ranking order (quota health, weak score, policy, reset, cost, effort). Start on the ranked first candidate's tier-meeting effort (effort knee applies), or a higher rated `preferences.orchestrator.defaults[<provider>]` up to `max_effort`.
- **Climb (same provider)**: add the start model's strictly higher-scoring rated efforts up to `max_effort`, then each higher-scoring effort (`<= max_effort`) of other same-provider candidates in rank order, keeping at most `max_escalations + 1` rungs (default 3). An explicit `preferences.orchestrator.ladder` list (`[provider:model@effort, ...]`) overrides `auto` after filtering to available, usable rungs and capping to `max_escalations + 1` (falling back to `auto` if none survive); there, the first surviving other-provider entry is the provider-switch rung. Climb only on an [escalation trigger](escalation.md#triggers-and-command).
- **Per-phase effort** (opt-in: `preferences.orchestrator.phase_effort: on`; keep the default `off` until the ledger holds about 10 runs per model@effort, `references/improvement.md`): at each phase boundary, use the role-appropriate effort. Plan and brief stay on the base rung (the rung launched or escalated to), review synthesis takes the next higher rated effort (up to `max_effort`), and supervise, wait, and land take the next lower one (never below `low`); model and provider stay the same. Use the base rung when comparing escalation targets.
- **Provider switch**: among other-provider candidates in rank order, pick the first with a rated effort (`<= max_effort`) scoring above the ladder's top score at its lowest such effort; if none exceeds the top, pick the highest-scoring other-provider rung (`<= max_effort`) and note it is not an escalation. Raising effort within the same provider is cheap; switch providers only at a phase boundary, because a cross-provider in-place switch hands the context over through a lossy summary (`references/harnesses.md`); ask the user before a provider switch.

## Escalation

After an incomplete implementer handback, send one continue message. If it recurs, select another eligible candidate.

1. **Order**: the next higher rated effort of the same model that meets the role's tier floor first (skipped for a reviewer on the implementer's model; a reviewer goes below the floor only when no candidate meets the tier), then the first model in the [worker ranking order](#worker-filtering-and-effort), same provider first, at its lowest effort that scores strictly higher; reviewers take the [reviewer fallback order](#reviewer-selection) instead. The target always scores strictly higher, so an escalation never steps down; when nothing scores higher, report to the user.
2. **Unscored rung**: a current rung without a rated score proves nothing; climb only to a higher rated effort of the same model, else ask the user.
3. **Cap**: use `preferences.escalation.max` per item and role, or `preferences.orchestrator.max_escalations` for the orchestrator (both default to 2). At the cap, including a limit of 0, report the item to the user with the evidence.
4. **Providers**: workers cross providers as a routine decision. The orchestrator searches every tier-meeting candidate on its own provider, its own model's higher efforts first (effort capped at `preferences.orchestrator.max_effort`, default `high`), and asks the user before a provider switch, at a phase boundary only; on `findings` with no higher same-provider rung it continues on its current rung.
5. **Exclusions**: a reviewer escalates only to a model other than the implementer's. Apply the quota and approval filters under [Worker filtering and effort](#worker-filtering-and-effort). Apply the approval gate in SKILL.md Step 7 before spending emergency quota.

*Done when*: the next rung and cause are recorded, or the owner receives the evidence for a stop.

## Failure-mode retries

Match a provider refusal before matching known infrastructure signatures. Apply the [accurate-brief rule](supervision.md#failure-mode-retries) when wording changes.

| How the child failed | Next action | Outcome |
|---|---|---|
| Quota error | Record the affected pool, group, or model as exhausted with its confirmed reset. For a replacement, use the switch and wakeup rules in [quota recovery](harnesses.md#quota-recovery-switch-in-place-new-child-or-scheduled-resume). | `quota` |
| Provider refusal | Retry the same instance up to `preferences.refusal.retries` times (default `1`), with the brief reworded when `preferences.refusal.reword_first` is true (default), otherwise unchanged. Then exclude that instance and dispatch the next eligible candidate for the same role with the same accurate brief. Stop and report to the owner once refusals for the item and role span `preferences.refusal.max_families` families (default `2`; the first family still uses its retries). Repo `Refusal` overrides all three. | `failed` (`refusal`) |
| Early implementer handback | Record the run and use [escalation](#escalation). | `incomplete` or `blocked-design` for a confirmed design block |
| Context or turn cap hit | Start a replacement ([confirm stop](supervision.md#confirm-stop-before-replacement)) with the partial results (branch, commit, last completed step) and a narrower scope covering only the remaining work. | `failed` |
| Tool or harness error | Retry once on the same model; if it recurs, choose the next eligible candidate after excluding the failing offer. | `failed` |
| Transient infrastructure or CI failure | Use the [single rerun](verification.md#known-infrastructure-failures-and-unstarted-pr-checks). | `ok` when the rerun passes, else `failed` |
| Stall | Use the [harness row](harnesses.md#harness-matrix) and supervise non-notifying children. | `stall` |
| Unknown | Retry once; a failed retry counts toward the retry ceiling. | `failed` |

Stop after two failed retries for the item across models. Count only context-cap, tool or harness errors, and unknown failures. Report the error, last messages, and available run evidence.

## Review and landing

Before review, compare `git diff --stat` and any manifest or lockfile changes against the brief's size budget and acceptance criteria in the child's worktree. Before landing, verify the reviewed range, reviewer relation under the harness policy, and any forge signal for the exact head. For a pending high-risk review, hold if another family is usable now or renews within `preferences.land_hold_hours` (default 4 h). If the gate permits landing, keep the follow-up for review after renewal. Apply the [owner-only exception rule](review.md#review-receipts) when requesting an exception.

## Plans and reporting

- Maintain `| Item | State | PR / issue | Needs owner |` in `Current state`, with `no` or `yes: <decision>` in `Needs owner`. Optional columns are `ID`, `After`, `Note`, and `Updated`. Put the work's own forge refs in `PR / issue` and prerequisite IDs in `After`.
- Check matching plan rows for a recorded answer before contacting the owner. On an answer, clear `Needs owner`, append the timestamped answer and source to the item note when writable, and notify the owning thread.
- Compare the observed token count with the effective [refresh threshold](supervision.md#context-refresh-at-batch-boundaries). Use harness signals when the threshold is disabled or the window is unknown.
- Before relaying ordinary child progress, compare the item state, owner decision, and failure class with the plan. Include other progress with the next state change.
- At batch close, skip a live retro start within `preferences.retro.min_gap_hours` (default 6 h, 0 disables). Start for three new unlinked friction rows since the last completed retro or for an eligible row under `preferences.retro.bypass_severity` (default `high`, P0/P1).
