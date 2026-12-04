# Selection rules

Every run: classification, tier lookup, effort selection, and model ranking. `scripts/orch.py classify` and `scripts/orch.py select` implement these exact rules. Branches live beside this file: an unavailable preferred or tier-meeting model in `references/fallbacks.md`, the reviewer in `references/review.md`, the orchestrator's own model in `references/orchestrator.md`.

## Classification rubric (`orch.py classify`)

Score all six criteria from `0` to `2`, then run `scripts/orch.py classify --size N --uncertainty N --deps N --consequences N --verification N --coordination N` and follow its `action:` line (pass its `rubric:` value to `orch.py log --rubric`).

| Criterion | 0 | 1 | 2 |
|---|---|---|---|
| `size` | one file / ≤50 lines | a few files / ≤300 lines | many files or >300 lines |
| `uncertainty` | fully specified: location and fix known | location known, approach open | root cause or location unknown |
| `deps` | self-contained | one shared interface | cross-module / schema / migration |
| `consequences` | local and easily reverted | shared behaviour other users or repos rely on | any Risk trigger or repo `High risk:` trigger |
| `verification` | one test proves it (acceptance test clear up front) | several tests or a manual check | a wrong answer is costly and hard to detect |
| `coordination` | one phase and one child | two phases or 2–3 children | three or more phases, four or more children, a dependency chain (stacked PRs), or multi-repo |

Without Python, map the scores directly:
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

## Risk triggers (any one → high)
Destructive or irreversible operations, security/auth/secrets, production data or infra, publishing/releases, or billing/money, plus any extra triggers listed under `High risk:` in repo policy (`references/repo-policy.md`). High risk raises the reviewer tier (`references/review.md`) and requires one user approval before the irreversible step (`SKILL.md` Step 7).

## Effort knee and missing efforts
Evaluate rated efforts in order (`none < low < medium < high < xhigh < max < ultra`). An active `preferences.approved_emergency` grant for `model-id@effort` unlocks that effort on an eligible model. A `model-id` or `provider-id:*` grant also admits matching emergency-cost models and their efforts. Apply the tier floor, effort knee, and role cap to each eligible effort. See [approval windows](assets-updates.md) for expiry.
1. Pick the lowest rated effort whose score meets the tier floor.
2. **Effort knee**: if stepping down to the immediately lower rated effort drops the score by `<3` points and the lower score still meets the tier floor, take that lower effort once.
3. **Missing efforts**: evaluate only rated efforts during selection. When no rated effort meets the floor and higher non-emergency efforts are missing, skip the model and note those efforts for one-time research (`references/research-unrated.md`).

## Filter and ranking order
Expired `exhausted_until` / `resets_at` timestamps (provider or group) clear to `ok` automatically. `--available` takes the discovery pairs inline or as `@<file>` (commas or newlines; `#` comments ignored). It accepts catalog IDs, names, aliases, and vendor-qualified IDs. Use the provider and model spelling from the dispatch action. For an ambiguous spelling, rerun with an unambiguous discovery ID or alias.

**Quota pools**: a pool is one provider entry in `assets.yaml` (an account or subscription shared by all its models and by every conversation on that account), or one `groups[]` entry when the provider declares quota groups (e.g. Antigravity reports one group for its Gemini models including `Orchestrator (Neon)`, one for Claude/GPT, and one for Argon). A per-model cap that a subscription enforces apart from the shared pool (e.g. a top model's weekly limit) locks only that model (`orch.py exhaust` scope rules in `references/quota-errors.md`). On exhaustion, pick a fallback whose pool still has quota for that model; when the whole pool is exhausted, the fallback comes from another pool. Same-pool upgrades at a `stage` phase boundary are not fallbacks and stay valid.

1. **Filter** (in this exact order):
   1. Exclude providers with `pay_per_use: true` or `policy: avoid`.
   2. Exclude providers with `status: exhausted`, and models whose quota group has `status: exhausted` (and `status: low` at provider or group level when running with `--fail-on-low`). Providers without `groups` use provider-level status alone.
   3. Exclude models missing from the catalog (note for one-time research). Offers inferred from the suffix of a vendor-qualified ID require a provider entry in `assets.yaml`. Direct catalog matches on unlisted providers use `status: ok` and `policy: normal`.
   4. Require an active model or provider approval for `cost: emergency`.
   5. Exclude models with `rating: unrated` (note for one-time research).
   6. Exclude models whose eligible rated efforts fall below the tier floor.
2. **Rank** remaining candidates. For implementers, move a rung with at least `preferences.select.early_handback_limit` distinct incomplete runs (default `2`, `0` disables) in `preferences.select.early_handback_window_hours` (default `24`) after eligible rungs without repeated handbacks. Group by exact provider instance, catalog model, and effort. Within each group, rank by:
   1. **Preferred strength/family (implementer)**. `--ui` ranks `ui-ux-review` strengths first. `--prefer-family <family>` sets a task-specific family, including repo `Models:` preferences. For non-UI work without that flag, `preferences.implementer_family` ranks a catalog family first among usable, tier-meeting offers. It defaults to `null` (pool ranking). When the configured family has no eligible offer, proceed with the best eligible offer.
   2. **Quota health**: on T3+ work, `low` lowers rank. Over pace also lowers rank for `normal` and `preserve` pools. `manual_reset: true` skips both ranking penalties.
   3. **Weak score**: on T3+ work, a model with `confidence: low` or a best eligible rated score within the role's max effort less than 3 points above the tier floor sorts after the others; it stays a candidate.
   4. **Policy**: `ending` > `spend-first` > `normal` > `preserve`.
   5. **Sooner reset/renewal**: earliest future timestamp from `renews` (when `policy: ending`) or the model group's `resets_at` (when present) / provider `resets_at` / `resets` / `renews` (ISO time, date-only as end of day, or cadence `5h`/`daily`/`weekly`/`monthly`).
   6. **Lower cost class**: `cheap` < `normal` < `expensive` < `emergency`.
   7. **Lower effort** in the order above, then lower score.
   8. **Direct catalog match** breaks a tie between offers for the same model in one provider pool. Discovery order breaks ties across pools.

`status: low` and `policy: preserve` only rank a pool lower; neither holds work. Follow the `select` action line, including a manual-reset request when all tier-meeting offers on a provider with `manual_reset: true` are exhausted and restoring that provider would win the selection (`references/assets-updates.md`). Do not add `--fail-on-low` to avoid a `low` pool; it is a pre-flight check that blocks with exit `3` (`references/harnesses.md`, step 5).

Use the ranking, the effort knee, and each phase's tier to choose a model. Limit quota spend further with delta re-reviews (`references/review.md`) and a per-pool cap on parallel children (`references/supervision.md`).

**Short quota reset**: `select` can queue one implementer or reviewer step when all remaining offers are same-family `preserve` pools that are over pace or have no pace data, and an equivalent blocked offer will recover soon. A parsed `exhaust` limit counts for any pool policy; sampled window limits require `spend-first` and over-pace remaining offers. Follow `queue only this step` through [Deferred launch](supervision.md#deferred-launch) and keep the rest of the run active.

**Pace without Python**: use a [quota reading](assets-updates.md) from the current window with its reset still ahead. Count a `monthly` window from the same date in the previous month, capped at its last day. Over pace means at least 25% used and usage greater than 1.5 times the percentage elapsed. For a short quota reset, remaining offers must be same-family `preserve` pools that are over pace or lack pace data; the renewing offer must meet the same tier and constraints. A sampled window requires a `spend-first` renewing pool and over-pace remaining offers; a parsed `exhaust` limit can belong to any pool policy. A parsed limit reported by `exhaust` counts even without a matching sample. Queue only if all confirmed limits clear within 90 minutes. Retry two minutes after the last blocking reset.

**`select` output**: ends with one `action:` line (`dispatch`, `stage:`, `queue only this step`, `hold until <time>`, `ask the user once`, `rerun select without --fail-on-low`, `fix <argument>`, `no usable model`, or `no tier match`) that maps the outcome to the next step. Skipped candidates print as `note:` lines grouped by reason; `--full` adds the detail lines.

**Service tier.** `providers[].service_tier` defaults to `default`. Use `fast` for standing approval or `fast-when-approved` with `preferences.approved_fast`. The catalog (including local overrides) supplies `quirks.<instance-or-backend>.fast_quota_multiplier`. Follow the dispatch action's `service_tier`, verify it on the harness, and record the effective value with `orch.py log --service-tier default|fast`. The ledger records its quota weight. Rerun `select` before resuming queued or staged work to apply current approvals.

## Tool needs
Check `references/harnesses.md` before choosing a provider when the task requires browser, device, or network tools.
