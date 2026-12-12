# Selection rules

Every run: classification, tier lookup, effort selection, and model ranking.

## Classification rubric (`orch.py classify`)

Score all six criteria from `0` to `2`, then run `scripts/orch.py classify --size N --uncertainty N --deps N --consequences N --verification N --coordination N` and follow its `action:` line (pass its `rubric:` value to `orch.py select --rubric`).

| Criterion | 0 | 1 | 2 |
|---|---|---|---|
| `size` | one file / ≤50 lines | a few files / ≤300 lines | many files or >300 lines |
| `uncertainty` | fully specified: location and fix known | location known, approach open | root cause or location unknown |
| `deps` | self-contained | one shared interface | cross-module / schema / migration |
| `consequences` | local and easily reverted | shared behaviour other users or repos rely on | any Risk trigger or repo `High risk:` trigger |
| `verification` | one test proves it (acceptance test clear up front) | several tests or a manual check | a wrong answer is costly and hard to detect |
| `coordination` | one phase and one child | two phases or 2–3 children | three or more phases, four or more children, a dependency chain (stacked PRs), or multi-repo |


## Required tier (complexity × risk)

Run `scripts/orch.py classify` with the rubric scores and follow its `action:` line for the tier.

## Risk triggers (any one → high)
Destructive or irreversible operations, security/auth/secrets, production data or infra, publishing/releases, or billing/money, plus any extra triggers listed under `High risk:` in repo policy (`references/repo-policy.md`). High risk raises the reviewer tier (`references/review.md`) and requires one user approval before the irreversible step (`SKILL.md` Step 7).

## Effort knee and missing efforts

Use [Step 3](../SKILL.md#3-choose-model--effort) to select for the item and follow the `action:` line. [Research unrated offers](research-unrated.md) when a needed model or effort lacks evidence.

## Filter and ranking order

**Quota pools**: a pool is one provider entry in `assets.yaml` (an account or subscription shared by all its models and by every conversation on that account), or one `groups[]` entry when the provider declares quota groups (e.g. Antigravity reports one group for its Gemini models including `Orchestrator (Neon)`, one for Claude/GPT, and one for Argon). A per-model cap that a subscription enforces apart from the shared pool (e.g. a top model's weekly limit) locks only that model (`orch.py exhaust` scope rules in `references/quota-errors.md`). On exhaustion, pick a fallback whose pool still has quota for that model; when the whole pool is exhausted, the fallback comes from another pool. Same-pool upgrades at a `stage` phase boundary are not fallbacks and stay valid.

`status: low` and `policy: preserve` lower rank by themselves. A qualifying short reset can still queue one step. Follow the `select` action and [deferred launch](supervision.md#deferred-launch) if it queues. Do not add `--fail-on-low` to avoid a `low` pool. Use it for a pre-flight check.

Limit quota spend with delta re-reviews (`references/review.md`) and a per-pool cap on parallel children (`references/supervision.md`).

**Service tier.** [Verify dispatch](harnesses.md#verify-dispatch) with the chosen tier. Rerun `select` before resuming queued or staged work.

### Implementer calibration

Run `orch.py history --calibration --check [--now ISO]` to inspect coverage, snapshot discounts, and
walk-forward Brier, log-loss, and pick flips. The check trains on outcomes available before each prediction.
Flip rates use receipts that recorded eligible offers and their hard precedence. Earlier receipts still
contribute to outcome estimates when they identify an attempt.

Set `preferences.selection.calibration` to `advisory` (default) to keep the current pick and show at most
one note identifying which eligible offer `on` would pick. `auto` uses advisory behavior in this release.
Use `on` after the owner approves applying the evidence, or `off` to turn calibration off. `select` and
`launch` use the same implementer ranking. See [rebalance](supervision.md#supervision-loop) for pool moves.

The score uses three outcomes: first-round clean (1), fixed in review (0.5), and severe failure (0).
Estimates shrink model-and-effort evidence toward a complexity/risk baseline. A dated executed snapshot
shift or a catalog model's `prior_epoch: YYYY-MM-DD` weights older evidence by 0.30. Unknown outcomes still
count toward coverage.

| `preferences.selection` key | Default | Effect |
| --- | --- | --- |
| `calibration_prior_weight` | 10 | Shrinkage weight, halved for low-confidence and estimated models |
| `calibration_half_life_days` | 30 | Recency half-life |
| `calibration_scale_per_pct` | 0.20 | Score points per quality percentage point |
| `calibration_max_points` | 5 | Absolute calibration cap |
| `total_max_points` | 7 | Absolute cap on calibration plus quota surplus |
| `tie_margin` | 1 | Evidence band width before the reset tie-break when quota surplus contributes zero points |
| `min_coverage` | 0.60 | Required joint context coverage |
| `calibration_cross_cost` | `surcharge` | Emergency promotion margin. `never` prevents evidence-only promotion and `free` uses the band width |
| `calibration_emergency_surcharge` | 2 | Extra points required for emergency promotion under `surcharge` |
| `calibration_exclude` | `[]` | Model or provider:model selectors that use baseline evidence |

Existing `select.measured_cost` settings still govern legacy comparisons. An explicit `enabled: false`
also disables calibration unless `selection.calibration` is set. `window_days` supplies the half-life
when its new key is absent. `min_items` sets the evidence threshold for the secondary tie-breaks of
extra rounds and severe rate.

### Quota pacing

Run `orch.py history --pacing [--now ISO]` to see projections from current probe readings.
Set `preferences.quota.pacing` to `advisory` (default) to keep current rankings and show at most one surplus advisory,
`legacy` for the original binary pacing alone, or `on` to apply the projected reserve and surplus to ranking.
A projection uses a reading younger than `preferences.quota.reading_max_age_minutes` (120) to estimate average use
through reset. The projected reserve penalty requires at least 25% usage and 10% of the window elapsed at observation.
Metered budget projections use the elapsed threshold. Near-reset surplus can use readings from 0% usage.
Legacy over-pace penalties still apply in `on`, including for stale windows and high-risk work.

`preferences.quota.high_risk_reserve_percent` (15) favors other pools for routine work when projected use
enters the reserve. High-risk and T4 work can use the reserve, as can routine work on the only eligible offer.
Ending and spend-first pools have no reserve. Pacing skips manual-reset pools. The surplus nudge is capped
at 2.5 points, applies during the final 15% of the window, and excludes emergency models and efforts,
fast and ultrafast offers, and metered pools. `preferences.select.tie_margin` (0.5 points) groups evidence
scores by distance from the strongest remaining score. When quota surplus contributes points, this margin
also applies to the combined calibration and surplus evidence.

For a pay-per-use provider, set `budget_usd` and `budget_window` (a quota duration such as `monthly`).
A reading for that window can supply `spent_usd` or `used_percent`, along with `observed_at` and `resets_at`.
Use the projection to conserve spending. Existing pay-per-use eligibility and approval rules still apply.

## Tool needs
Check `references/harnesses.md` before choosing a provider when the task requires browser, device, or network tools.
