# Selection rules

Every run: classification, tier lookup, effort selection, and model ranking.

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


## Required tier (complexity × risk)

Run `scripts/orch.py classify` with the rubric scores and follow its `action:` line for the tier.

## Risk triggers (any one → high)
Destructive or irreversible operations, security/auth/secrets, production data or infra, publishing/releases, or billing/money, plus any extra triggers listed under `High risk:` in repo policy (`references/repo-policy.md`). High risk raises the reviewer tier (`references/review.md`) and requires one user approval before the irreversible step (`SKILL.md` Step 7).

## Effort knee and missing efforts

Run `scripts/orch.py select` and follow its `action:` line. [Research unrated offers](research-unrated.md) when a needed model or effort lacks evidence.

## Filter and ranking order

**Quota pools**: a pool is one provider entry in `assets.yaml` (an account or subscription shared by all its models and by every conversation on that account), or one `groups[]` entry when the provider declares quota groups (e.g. Antigravity reports one group for its Gemini models including `Orchestrator (Neon)`, one for Claude/GPT, and one for Argon). A per-model cap that a subscription enforces apart from the shared pool (e.g. a top model's weekly limit) locks only that model (`orch.py exhaust` scope rules in `references/quota-errors.md`). On exhaustion, pick a fallback whose pool still has quota for that model; when the whole pool is exhausted, the fallback comes from another pool. Same-pool upgrades at a `stage` phase boundary are not fallbacks and stay valid.

`status: low` and `policy: preserve` lower rank by themselves. A qualifying short reset can still queue one step. Follow the `select` action and [deferred launch](supervision.md#deferred-launch) if it queues. Do not add `--fail-on-low` to avoid a `low` pool. Use it for a pre-flight check.

Limit quota spend with delta re-reviews (`references/review.md`) and a per-pool cap on parallel children (`references/supervision.md`).

**Service tier.** Use the [harness dispatch and verification procedure](harnesses.md#requested-vs-effective-model-after-every-dispatch). Rerun `select` before resuming queued or staged work.

## Tool needs
Check `references/harnesses.md` before choosing a provider when the task requires browser, device, or network tools.
