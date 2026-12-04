# Repository orchestration policy

A target repository may configure orchestration overrides in `.agents/orchestration.md` (the whole file is the policy; checked first) or in `AGENTS.md` under `## Orchestration` (optionally with a one-line pointer in `AGENTS.md` to `.agents/orchestration.md`). Every line is optional; absent policy or omitted lines fall back to skill defaults.

Run `python3 scripts/orch.py policy --check` (add `--repo <dir>` outside the repo) to validate the policy and follow its final `ok:` or `error:` line.

## Contract

Start the section (recommended) with the prose intro line `Repository policy for the agent-orchestration skill; it overrides the skill's defaults here.` so agents without this skill understand what the section governs. Prose paragraph lines before the first `- Key: value` bullet are allowed; non-bullet lines after bullets start fail validation. Each key takes one `- Key: value` bullet; the field tables below give each key's grammar, and **Example** shows a full section.

### Typed fields

| Field | Grammar | Effect and validation (`orch.py policy --check`) |
|---|---|---|
| `Models` | `;`-separated `<task-type> → family:<catalog family>`, optional trailing `(<note>)` | `<catalog family>` must match a `family` in `catalog.yaml` (or `catalog.local.yaml`); relative links in `(<note>)` must resolve. Unmet preferences follow `references/fallbacks.md`. |
| `High risk` | `;`-separated items: `<glob>` (`db/migrations/**`), `source:<repo-relative path>` (file defining risky paths), or `class:<short phrase>` (judgment class) | Additive to Step 2 (Classify) in `references/selection.md`. Globs must be repo-relative without spaces, commas, braces, or `..`; `source:` files must resolve inside the repo and exist. |
| `Known failures` | `;`-separated `/regex/ => <action>` where `<action>` is `rerun` or a command in backticks | Matched before code investigation (`references/verification.md`, `references/supervision.md`). Regex must compile (always case-insensitive; flags unsupported). `orch.py failure` loads these from `--repo` automatically. |
| `Repo-name` | canonical basename, e.g. `example-app` | `log` uses this for the repo before git inference. `--repo` overrides it. |
| `Ledger` | JSON object with optional `daily_min_ratio` (number 0–1), `daily_min_baseline_rows` (positive integer), `daily_timezone` (`local` or IANA name), `friction_default_category` (category), `friction_default_severity` (`P0` through `P3`) | Defaults `0.5`, `20`, `local`, `unknown`, `P3` via `preferences.ledger` (`references/improvement.md`). Pass `--repo-dir DIR` for the repo's daily thresholds. Also accepts `usage_enabled` (boolean) and positive integers `usage_source_bytes` and `usage_max_rows`. A repo may disable usage capture or lower either user limit. Enable capture in user assets (see [usage telemetry](usage.md)). |
| `Usage` | JSON object with optional boolean `flag_unapproved_fast` | Overrides `preferences.usage.flag_unapproved_fast` (default `true`) for run alerts in `history` and `tick`. See [usage telemetry](usage.md). |
| `Context` | JSON object with optional `refresh_percent` (integer 1–100 or `null`) and `refresh_tokens` (positive integer or `null`) | Overrides user context settings for batch-boundary refresh. Within a layer, `refresh_tokens` takes precedence. An explicit `null` disables the token trigger. Default and usage in [Context refresh](supervision.md#context-refresh-at-batch-boundaries). |
| `Tick` | JSON object with optional positive integers `interval_minutes`, `stall_minutes`, `max_quiet_ticks`, `pr_hold_hours`, `signal_timeout_seconds`, non-negative `jitter_seconds` (integer), `stall_minutes_by_work_type` (lowercase slug to positive minutes), and `signals` (array of local signal names) | Overrides `preferences.tick`. The repo can only lower the user timeout. Work type overrides merge by type. Defaults in `references/supervision.md`. |
| `Surface` | JSON object with optional [surface settings](#surface-settings) | Overrides `preferences.surface` for `orch.py surface` and implementation routing with `scope`. |
| `Supervision` | JSON object with optional `report_progress` (`on-state-change` or `always`) | Overrides `preferences.supervision.report_progress` (default `on-state-change`) for child progress relays. |
| `Release` | JSON object with optional `notify` (`active-only`, `all`, or `none`) | Overrides `preferences.release.notify` (default `active-only`) for the maintainer's release recipient list. |
| `Board` | JSON object with the optional [board settings](#board-settings) below | Overrides `preferences.board` for plan state, decision routing, and board commands in the current checkout or `--repo DIR`. |
| `Review-options` | JSON object with optional positive integer `max_rounds`, boolean `stop_on_regression`, `after_cap_blocking` array of distinct `regression-vs-base`, `security`, or `data-loss` values, `after_cap_nonblocking` array containing `follow-up` and optionally `accepted-risk`, and non-negative integer `max_self_passes` | Overrides `preferences.review`. Use `[]` for an empty blocking list and `["follow-up"]` to require issues. Also accepts booleans `cross_family_high_risk` and `allow_authorized_exception` (both default `false`, see [review receipts](review.md#review-receipts)). `by_harness` maps a harness ID to `{"cross_family_high_risk": true|false}`; see [precedence](harness-settings.md#review-requirement). |
| `Refusal` | JSON object with optional nonnegative integer `retries`, boolean `reword_first`, and positive integer `max_families` | Overrides `preferences.refusal.retries`, `reword_first`, and `max_families` for all provider refusals. |
| `Review-skip` | `;`-separated `provider-instance -> repo-relative-glob` entries | Excludes instances from reviewer selection for matching `--paths`. Omitted means no skips. |
| `Rebalance` | `auto`, `suggest`, or `off` | Overrides `preferences.rebalance`. Auto moves require a harness that can reconfigure the idle thread. |
| `Worker-self-review` | `none`, `cheap`, or `full` | Overrides `preferences.worker_self_review` for worker briefs. |
| `Review-signal` | `status:<context>`, `label:<name>`, or `none` | Overrides `preferences.review.signal` (default `none`). Gates landing on the exact-head review. |
| `Review-attest` | `reviewer` or `orchestrator-with-run-id` | Overrides `preferences.review.attest` (default `reviewer`). The latter lets an orchestrator relay a reviewer's evidence. |
| `Prod` | `;`-separated host names or glob patterns | Defines production targets for `prod-check`. |
| `Prod-changes` | `delegate`, `direct-on-incident`, or `ask` | Overrides `preferences.prod_changes` (default `delegate`). |
| `Prod-window-override` | `ask` or `allow` | Overrides `preferences.prod_window_override` (default `ask`) when shortening an observation window. |
| `Owner-language` | language tag, e.g. `es` | Reporting language when `preferences.owner_language` is absent. Then fall back to the owner's messages. |
| `Report-acks` | `true` or `false` | Overrides `preferences.report_acks` (default `false`). `no-reply` always stays silent. |
| `Retro` | JSON object with `max_groups_per_day` (positive integer), `min_gap_hours` (nonnegative integer), and `bypass_severity` (`critical`, `high`, `medium`, `low`, `off`), all optional | Overrides `preferences.retro` for this repo. |

### Descriptive fields

`Implement`, `Review`, `PR`, `Land`, `Conversations`, `Evidence`, `Checkpoints`, and `Retro land` accept free text with markdown links (`[label](path#anchor)`). `orch.py policy --check` verifies that every relative link resolves inside the repo and any linked `SKILL.md` file exists. Unknown keys, duplicate keys, nested/`+` bullets, and non-bullet lines after bullets start fail validation.

| Field | Effect |
|---|---|
| `Implement` | Skills or guides the implementing worker must follow (named explicitly in implementation briefs; may reference repo overlap tooling for `references/supervision.md`). |
| `Review` | Review skills or checklists the reviewer must apply (named explicitly in review briefs). |
| `PR` | Skill or workflow used to open or update pull requests (named explicitly in PR briefs). |
| `Land` | Exact command or process used in Step 5 (Land). |
| `Conversations` | With `ask` or free text, `surface` asks for owner approval. With `allow` or an omitted field, `surface` follows `preferences.new_conversations` (default `ask`). |
| `Evidence` | Verification evidence expected by change type (`references/verification.md`), scaled by `preferences.evidence` in `assets.yaml` (Precedence 2). |
| `Checkpoints` | User-visible surfaces or taste choices that trigger a design checkpoint (`references/verification.md`). |
| `Retro land` | Command that re-checks a `retro` issue's PR against its label's `<lane>` on the SHA to be queued or merged and returns the lane and verifier to apply (`references/improvement.md`). |

Add the `Retro land` line only after the repo's agents and CI run agent-orchestration v0.25.0 or later: earlier `orch.py policy --check` rejects it as an unknown key.

### Board settings

Set these keys under `preferences.board` in assets or in the project policy's `Board` object.

- `close_after_days` (default `2`). Non-negative integer. Days after all items are done before the board suggests closing the plan. Use `0` for immediate eligibility.
- `stale_hours` (default `24`). Positive integer. Age of active plan data that marks it stale.
- `language` (default `en`). Dashboard language tag.
- `reconcile` (default `false`). Boolean. Enables forge reads for the board and supervision. Use `orch.py board --reconcile` for a one-off read. `item sync` opts in itself.
- `default_repo` (default `null`). `owner/repo` for bare `#N` refs. A plan's `Repo: owner/repo` header takes precedence.
- `forge_cache_ttl_seconds` (default `1800`). Non-negative integer. Seconds to reuse a successfully fetched forge state. Use `0` to bypass the cache.
- `forge_batch_size` (default `100`). Positive integer. Maximum refs per GitHub GraphQL request or inclusive range.
- `forge_timeout_seconds` (default `10`). Positive integer. Seconds allowed per forge request.
- `nudge_timezone` (default `UTC`). `local` or an IANA timezone. Day boundary for `board --nudge` claims per plan and all-plans `tick` claims per recipient and conversation.
- `thread_id_max_chars` (default `200`). Positive integer. Maximum conversation ID length for item assignments, owner routing, and batch tick snapshots.
- `state_prefixes`. Map of `needs-owner`, `in-progress`, `pending`, `done`, or `blocked` to distinct non-empty prefix lists. See [example assets](../assets/assets.example.yaml) for the English defaults and a localized override. The first `pending` and `done` prefixes supply the new-item and synced states.

Configure a plan-specific repo in its header when plans cover different repositories. GitHub reconciliation uses `gh` and recognizes `#N`, `owner/repo#N`, `owner/repo #N`, their inclusive ranges, and GitHub issue and pull request links.

## Surface settings

Set these keys in `preferences.surface` or override them with `Surface`. The orchestrator triggers route work to a coordinating conversation. `delegate_high_risk` routes implementation from that conversation to a worker.

| Key | Type | Default |
|---|---|---|
| `delegate_high_risk` | boolean | false |
| `orchestrator_min_phases` | positive integer | 3 |
| `orchestrator_min_children` | positive integer | 4 |
| `orchestrator_min_hours` | positive integer | 4 |
| `orchestrator_on_stacked` | boolean | true |
| `orchestrator_on_other_repo` | boolean | true |
| `orchestrator_on_owner_steers` | boolean | true |

## Invalid policy

Only the typed format is accepted; free-text `Models`, `High risk`, and `Known failures` values are errors. On an `error:` from `orch.py policy`, the orchestrator proceeds with skill defaults for the invalid field(s) and tells the user once (converting the repo policy is the user's call). `orch.py failure` ignores invalid `Known failures` entries and notes that `orch.py policy` explains them.

`orch.py land-check` holds landing on an unreadable repo policy or an invalid review-gate field. Follow its `action:` line to repair the policy.

## Precedence

1. **User's explicit instruction** — overrides everything for the current request.
2. **User's `assets.yaml` and harness rules** — keep authority over quota limits (`low_threshold`, `exhausted_threshold`, `exhausted_until`), `preferences.ui_fallback` when a preferred family is exhausted, `preferences.below_tier` when every tier-meeting model is out of quota (`references/fallbacks.md`), `preferences.evidence` (user-wide evidence priorities and deprioritized checks), `preferences.owner_language`, `pay_per_use`, `policy: avoid`, the ask-once gates in `SKILL.md` Step 7 (`preferences.new_conversations`, `preferences.design_checkpoints`, `preferences.approved_emergency`), and service tier (`providers[].service_tier`, `preferences.approved_fast`). Assets and harness rules win on these, except new top-level conversations, where the stricter of `preferences.new_conversations` and the repo's `Conversations:` line applies.
3. **Repository policy (`.agents/orchestration.md` or `AGENTS.md` `## Orchestration`)** — overrides process preferences and skill defaults for the fields above. Omitted keys in typed maps use `assets.yaml`, then skill defaults.
4. **Skill defaults** — apply for any omitted line or when no policy is present.

## Applying policy in briefs

Load repo policy via `python3 scripts/orch.py policy` during Step 1 (Discover) — or read `.agents/orchestration.md` / `AGENTS.md` directly when Python is unavailable. In Step 4 (Brief), name the active phase's skills, commands, evidence requirements, and checkpoint triggers explicitly in `CONSTRAINTS` and `VERIFICATION` (`references/brief-template.md`) in addition to the general `AGENTS.md` read.

## Example

```markdown
## Orchestration
Repository policy for the agent-orchestration skill; it overrides the skill's defaults here.
- Implement: [implement-feature](.agents/skills/implement-feature/SKILL.md) per [repo guide](docs/guide.md)
- Review: [code-review](.agents/skills/code-review/SKILL.md)
- PR: [open-pr](.agents/skills/open-pr/SKILL.md)
- Land: `make land PR=<n>` per [release guide](docs/release.md#land)
- High risk: source:policy/risky-paths.txt; db/migrations/**; class:payments; class:auth
- Models: UI/UX work → family:anthropic; SQL migrations → family:openai
- Conversations: cross-repo follow-ups may open a new thread when user permits
- Evidence: UI changes → screenshots; API changes → red→green integration tests
- Checkpoints: new screens and public CLI flags
- Known failures: /forge (?:502|503)|lost runner/ => rerun; /lockfile corrupt/ => `rm -rf node_modules && npm ci`
- Retro land: `make retro-verify LANE=<lane>` on the PR's final HEAD
```
