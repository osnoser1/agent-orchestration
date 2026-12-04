# agent-orchestration

An [Agent Skill](https://agentskills.io/specification) that turns a coding-agent conversation into a **quota-aware orchestrator**: it routes work to subagents and models by task complexity, risk, and live provider quota, and enforces quality gates (red→green evidence, cross-family review, and a cheap final check by the orchestrator).

Works in multi-provider harnesses and inside single-provider harnesses. Models are read from harness discovery and `catalog.yaml`.

## How it is organized

| File | What | Changes |
|---|---|---|
| `skills/agent-orchestration/SKILL.md` | Process steps with completion criteria: discover → classify → choose → brief → gates → land | rarely |
| `skills/agent-orchestration/catalog.yaml` | Shared model facts: Artificial Analysis scores per effort, cost class, strengths, quirks | PRs |
| `~/.config/agent-orchestration/assets.yaml` | **Your** providers, probe config, policy, preferences, and live quota state (outside the repo; template: `skills/agent-orchestration/assets/assets.example.yaml`) | automatic probe / you |
| `skills/agent-orchestration/references/` | Selection, fallback, and review rules, orchestrator ladder & launch, quality escalation, batching & supervision loop, verification & design checkpoints, repo policy contract, delegation surface & harness matrix, brief template, quota probe/error rules, unrated-model research, improvement loop | rarely |
| `skills/agent-orchestration/scripts/orch.py` | **Optional**, stdlib-only Python 3.9+ helper (`probe`, `classify`, `select`, `launch`, `defer`, `followups`, `log`, `history`, `escalate`, `exhaust`, `status`, `failure`, `scope`, `land-check`, `policy`, `check`) | rarely |

Selection in brief (rules live in `skills/agent-orchestration/references/selection.md`, with shortfalls in `fallbacks.md` and the reviewer in `review.md`): complexity × risk sets a tier floor; usable rated models that meet it are ranked by preferred strength or family, quota health, weak score, policy, reset time, cost, and effort; the reviewer is chosen when its step starts, capability before independence. Two preferences cover shortfalls: `preferences.ui_fallback` (`proceed|defer|ask`) when a preferred UI/UX or family model is exhausted, and `preferences.below_tier` (`stage|wait|proceed`, default `stage`) when every tier-meeting model is out of quota, where `stage` prepares on a below-tier model and switches the same child to the tier-meeting model for the change and review.

Emergency models, `max`/`ultra` efforts, and pay-per-use APIs require one explicit approval. A missing assets file falls back to defaults (all discovered providers `ok`, policy `normal`) and reports that in one line.

## Install

Use the current [Node.js LTS](https://nodejs.org/en/about/previous-releases) for the installer, which itself needs Node.js 22.20 or later ([`skills`](https://github.com/vercel-labs/skills)).

```bash
npx skills add osnoser1/agent-orchestration --skill agent-orchestration -g
npx skills update agent-orchestration
npx skills remove agent-orchestration
```

For project-level installs, omit `-g`.

| Harness | User-level path | Native install option | Config-dir override |
|---|---|---|---|
| Antigravity | `~/.gemini/antigravity/skills/` (or `~/.agents/skills/`) | Copy `skills/agent-orchestration/` or pass `-a antigravity` | — (project `.agents/skills/`) |
| Claude Code | `~/.claude/skills/` | `/plugin marketplace add osnoser1/agent-orchestration` then `/plugin install agent-orchestration@agent-orchestration` | `CLAUDE_CONFIG_DIR` (symlink `~/.agents/skills/agent-orchestration` into `$CLAUDE_CONFIG_DIR/skills/`) |
| Codex CLI | `~/.agents/skills/` | `codex plugin marketplace add osnoser1/agent-orchestration` then `codex plugin add agent-orchestration@agent-orchestration` (also ships `agents/openai.yaml`) | `CODEX_HOME` |
| Gemini CLI | `~/.gemini/skills/` (or `~/.agents/skills/`) | `gemini skills install` or pass `-a gemini-cli` | — (project `.gemini/skills/`) |
| T3 Code | Inherits linked provider harness skill paths | Uses each linked provider's skill install | Per-provider (`CLAUDE_CONFIG_DIR`, `CODEX_HOME`) |
| Others via `skills` | Harness-specific path managed by `npx skills` | `npx skills add osnoser1/agent-orchestration --skill agent-orchestration -g -a <harness>` | Per-harness |

## Automatic quota tracking

Copy the example assets file (override the path with `$AGENT_ORCHESTRATION_ASSETS`):

```bash
mkdir -p ~/.config/agent-orchestration
curl -fsSL https://raw.githubusercontent.com/osnoser1/agent-orchestration/main/skills/agent-orchestration/assets/assets.example.yaml \
  -o ~/.config/agent-orchestration/assets.yaml
```

During discovery, `orch.py probe` records the reported active `windows` and updates summary fields. It marks pools `low` at `>=85%` (configurable via `preferences.low_threshold`) and `exhausted` at `>=98%` (configurable via `preferences.exhausted_threshold`), and clears expired lockouts. `select` compares current-window quota readings with elapsed time to rank quota health. [Selection rules](skills/agent-orchestration/references/selection.md)

- **Antigravity**: queries `agy -p "/usage" --output-format json < /dev/null` (zero-token cost; requires one-time sign-in in the interactive `agy` TUI) and persists per-group quotas under `groups:` so an exhausted model group excludes only its models; otherwise reports `unverified`.
- **Claude**: calls `GET https://api.anthropic.com/api/oauth/usage` per configured directory (`~/.claude` and any `$CLAUDE_CONFIG_DIR` via `probe: {kind: claude, config_dir: ...}`). Credentials stay local and are omitted from logs, `assets.yaml`, and the shared usage cache (`usage-cache/`, reused for `preferences.usage_cache_ttl_seconds`, default 300; `probe --fresh` skips it); missing tokens or HTTP 401 report `unverified`, and HTTP 429 backs off until `Retry-After` passes.
- **Codex**: scans today + yesterday `$CODEX_HOME/sessions/YYYY/MM/DD/rollout-*.jsonl` `token_count` events (`payload.rate_limits.{primary,secondary}`), ignoring expired windows (`resets_at <= now`).

When a child hits a quota error mid-run, the skill parses the reset time (`orch.py exhaust`), switches to the next candidate, and resends the brief with partial results.

*Manual fallback*: for facts no tool exposes (cancelling a plan, renewal dates, manual resets), tell the agent in plain language (e.g., `"I cancelled Codex, ends Nov 30"` or `"Claude reset"`); see `references/assets-updates.md`.

## Optional helper

```bash
python3 skills/agent-orchestration/scripts/orch.py probe
python3 skills/agent-orchestration/scripts/orch.py classify --size 2 --uncertainty 1 --deps 2 --consequences 1 --verification 1 --coordination 2
python3 skills/agent-orchestration/scripts/orch.py surface --phases 3 --children 4
python3 skills/agent-orchestration/scripts/orch.py select --complexity hard --risk high \
  --available antigravity:gemini-4-neon,claude:claude-opus-5-5,codex:gpt-6-2-sol
python3 skills/agent-orchestration/scripts/orch.py select --role orchestrator --coordination 2 \
  --available antigravity:gemini-4-argon,antigravity:gemini-4-neon,claude:claude-opus-5-5
python3 skills/agent-orchestration/scripts/orch.py launch task.launch.yaml
python3 skills/agent-orchestration/scripts/orch.py schedule-codex board orchestration-board --calendar hourly  # dry run
python3 skills/agent-orchestration/scripts/orch.py select --complexity standard --risk low --ui --ref "PR #42" \
  --available claude:claude-sonnet-5-5,antigravity:gemini-4-neon
python3 skills/agent-orchestration/scripts/orch.py defer --ref PR-42 --role implementer --complexity standard --risk low \
  --available claude:claude-opus-5-5,codex:gpt-6-2-sol
python3 skills/agent-orchestration/scripts/orch.py followups --due
python3 skills/agent-orchestration/scripts/orch.py log --complexity hard --risk high \
  --provider antigravity --model gemini-4-neon --effort high --outcome ok --findings 1 --repo my-app
python3 skills/agent-orchestration/scripts/orch.py history --last 5   # per ref: model, reviewer, outcome, findings, provisional, pending follow-ups
python3 skills/agent-orchestration/scripts/orch.py history --role implementer --by model,effort   # per model@effort: rework, findings, escalations, cost
python3 skills/agent-orchestration/scripts/orch.py escalate --role implementer --ref PR-42 --current codex:gpt-6-2-sol@medium \
  --cause rework --complexity standard --risk low --available codex:gpt-6-2-sol,claude:claude-opus-5-5   # next rung up, logged
python3 skills/agent-orchestration/scripts/orch.py exhaust antigravity "Individual quota reached… Resets in 4h29m1s" --model gemini-4-neon \
  --complexity standard --risk low --available antigravity:gemini-4-neon,codex:gpt-6-2-sol
python3 skills/agent-orchestration/scripts/orch.py status claude ok
python3 skills/agent-orchestration/scripts/orch.py failure "prompt is too long" --ref PR-42   # log flags + next action
python3 skills/agent-orchestration/scripts/orch.py scope --base origin/main --max-files 8 --max-lines 400 --expect "src/**" "tests/**"
python3 skills/agent-orchestration/scripts/orch.py land-check --ref PR-42 --risk high --available claude:claude-opus-5-5,antigravity:gemini-4-neon
python3 skills/agent-orchestration/scripts/orch.py plan-check ~/.config/agent-orchestration/plans/queue.md   # Current state bounded, history in queue.log.md
python3 skills/agent-orchestration/scripts/orch.py log --event friction --repo my-app --ref PR-42 --category tool-economy --severity P2 --note "child polled CI every 5 s"
python3 skills/agent-orchestration/scripts/orch.py ledger-check --repo my-app
python3 skills/agent-orchestration/scripts/orch.py review-round --ref PR-42 --run-id reviewer-run --result findings
python3 skills/agent-orchestration/scripts/orch.py rebalance ~/.config/agent-orchestration/plans/queue.threads.json --available pool-a:claude-sonnet-5-5,pool-b:claude-sonnet-5-5
python3 skills/agent-orchestration/scripts/orch.py tick ~/.config/agent-orchestration/plans/queue.threads.json
python3 skills/agent-orchestration/scripts/orch.py snapshot --from t3 page-1.json page-2.json --out snapshot.json
python3 skills/agent-orchestration/scripts/orch.py prod-check --target deploy/live/app --landed
python3 skills/agent-orchestration/scripts/orch.py report --event ready-42 --kind update --conversation-language es
python3 skills/agent-orchestration/scripts/orch.py retro-check --repo my-app
python3 skills/agent-orchestration/scripts/orch.py item queue.md "Write deployment checks" --state pending
python3 skills/agent-orchestration/scripts/orch.py decide queue.md review "Use the current scope" --source coordinator
python3 skills/agent-orchestration/scripts/orch.py board --mine owner-thread   # your plans, decisions, and conversation alerts
python3 skills/agent-orchestration/scripts/orch.py policy --check
python3 skills/agent-orchestration/scripts/orch.py policy --context-tokens 310000  # compare a reading with an optional configured threshold
python3 skills/agent-orchestration/scripts/orch.py check
python3 skills/agent-orchestration/scripts/orch.py check --available claude:claude-opus-5-5,codex:gpt-6-2-sol  # grouped note: lines for assets providers, local models, and follow-ups this harness does not offer
```

`probe`, `classify`, `select`, `launch`, `defer`, `escalate`, `exhaust`, `followups`, `failure`, `scope`, `land-check`, `plan-check`, `ledger-check`, `retro-check`, `snapshot`, `tick`, `rebalance`, `review-round`, `prod-check`, `report`, and `board` (`ledger-check`, `retro-check`, and `board` print `ok:` when nothing is due) end with one `action:` line (dispatch now, launch, stage, hold until a time, queue a step for a short quota reset, queue for the next batch, switch in place, ask once, trim, hold landing or land now): follow it instead of reading exit codes. Output is compact by default: lists stop at 10 items with `… N more (rerun with --full)`, repeated notes group by reason, and `--full` prints every detail line. `defer` gates quota and reviewer-family deferrals (refusing when `select` would dispatch or stage, queuing when `select`'s pool is at cap and no free pool gives an equally good pick via `--pool-busy` / `--pool-cap`, and recording a `resume` follow-up on `--user-hold` or a real hold). `exhaust` accepts selection arguments (or `--self --coordination <0|1|2>` using the orchestrator ladder, plus `--schedule <id>` to name the supervision schedule to pause on a hold) to record the lockout and print the next action in one call. `failure` classifies a child's error text (`quota|infra|refusal|context-cap|tool|unknown`, loading repo `Known failures:` automatically or overriding with `--known REGEX=>ACTION`), counts earlier retries for `--ref` from the ledger (`orch.py log --ref ... --failure-class ...`; an `--outcome ok` completion restarts the count), and stops at 2/2. `scope` compares the diff since the merge-base with the brief's file and line budget and lists manifests, lockfiles, files outside `--expect` globs, and stray files. `land-check` validates a configured `Review-signal` at every risk level and gates high-risk landings when a pending cross-family review is usable now or renews within `preferences.land_hold_hours` (default 4 h). `plan-check` warns when a plan file's `## Current state` section passes 150 lines or the file passes 40 KB. `retro-check` counts friction since the last completed retro's start, skips a retro already running, and calls for a fresh session when due. `board` lists plan items and open threads, with owner decisions first. `board --json` includes `stale_plans` and `language` alongside the item and thread data. `board --publish <file>` atomically writes that JSON. `tick` reports threshold crossings from thread snapshots and signals. `ledger-check` detects gaps and daily volume drops and migrates configured repo aliases. `rebalance` compares active threads with usable pools offering their model. `review-round` records review rounds and reports when to stop. `prod-check` applies declared production gates. `report` deduplicates owner-facing events. `policy` parses and validates `.agents/orchestration.md` or `AGENTS.md` `## Orchestration` (`--check` also verifies relative links and `SKILL.md` paths).

`orch.py plan close <plan> --note TEXT` retains a finished plan and removes it from the board.

`orch.py usage` captures opt-in run metrics. `orch.py export-sessions` exports native session IDs for exact T3 attribution. `orch.py history --usage` summarizes coverage, and `orch.py history --role orchestrator --context` compares recorded refreshes. See [usage telemetry](skills/agent-orchestration/references/usage.md).

Exit codes (only the final `action:` line carries the decision): `0` ok · `1` error · `2` no tier match (`select` / `exhaust` with selection args) · `3` blocked by pre-flight threshold or policy gate (`low` ≥85%, gated, `ui_fallback: defer|ask`, or a `land-check` or `prod-check` hold) · `4` quota hit (`exhausted` / ≥98%) · `5` `defer` refused (usable model exists).

## Extending per repository

All extension points live at two layers:

1. **Per-repository policy (`.agents/orchestration.md` or `AGENTS.md` `## Orchestration`)** — add an optional policy in `.agents/orchestration.md` (checked first) or in `AGENTS.md` under `## Orchestration` to override process defaults, extra high-risk triggers, model preferences, conversation guidance, verification evidence, design checkpoints, and known infrastructure failure remedies. Every line is optional; absent policy uses defaults. `Models`, `High risk`, and `Known failures` accept only the typed format; `orch.py policy --check` validates it. See `skills/agent-orchestration/references/repo-policy.md`.

```markdown
## Orchestration
- Implement: [implement-feature](.agents/skills/implement-feature/SKILL.md)
- Review: [code-review](.agents/skills/code-review/SKILL.md)
- PR: [open-pr](.agents/skills/open-pr/SKILL.md)
- Land: `bun run land <pr>`
- High risk: source:policy/risky-paths.txt; db/migrations/**; class:payments; class:auth
- Models: UI/UX work → family:anthropic; SQL migrations → family:openai
- Conversations: cross-repo follow-ups may open a new thread when user permits
- Evidence: UI changes → screenshots; API changes → red→green integration tests
- Checkpoints: new screens and public CLI flags
- Known failures: /forge (?:502|503)|lost runner/ => rerun; /lockfile corrupt/ => `rm -rf node_modules && npm ci`
```

2. **Per-user configuration (outside git)** — lives in `~/.config/agent-orchestration/` (or beside `$AGENT_ORCHESTRATION_ASSETS`):
   - `assets.yaml`: your providers, probe config, policies, live quota state, `preferences.ui_fallback` (`proceed|defer|ask`), `preferences.below_tier` (`stage|wait|proceed`), `preferences.new_conversations` (`ask|allow`), `preferences.design_checkpoints` (`ask|delegate`), `preferences.land_hold_hours`, `preferences.evidence`, `preferences.tier_floors`, and deferred `followups`.
   - `catalog.local.yaml`: local model ratings or overrides merged on top of `catalog.yaml`.
   - User-local batch plans / durable supervision summaries (e.g. `~/.config/agent-orchestration/plans/`): kept outside repositories and public trackers (`skills/agent-orchestration/references/supervision.md`).

**Precedence**: explicit user instruction > `assets.yaml` (quota, pay-per-use, emergency spending, conversation authorization, design-checkpoint gate, user evidence priorities) and harness rules > repo policy (`skills/agent-orchestration/references/repo-policy.md`) > skill defaults.

## Improving the skill

Consumer repositories feed orchestration findings back upstream rather than patching installed skill copies locally (`skills/agent-orchestration/references/improvement.md`):

- **Decision ledger**: `orch.py log` appends one structured JSON line per delegation (selection + completion) to `ledger.jsonl` next to `assets.yaml` — timestamp, canonical repo name, delegation surface (`subagent|conversation`), task class, chosen model/effort, reviewer, outcome (`ok|failed|quota|stall|rework`), and review findings count. Prompts, code, secrets, full paths, and personal data are never recorded. `orch.py history` answers which-model, which-reviewer, outcome, and pending-follow-up questions per `--ref` item.
- **Retrospective findings**: during a repo's retrospective (`retro` / `retro-dispatch`), file an upstream issue on `osnoser1/agent-orchestration` using `.github/ISSUE_TEMPLATE/retro-finding.md` with ledger evidence for wrong model/effort choices, quota surprises, stalled children, brief gaps, or missing harness quirks. Submit new or updated model ratings as a PR editing `skills/agent-orchestration/catalog.yaml` with `orch.py check` passing.
- **Keeping installs current**: check and update at the start of every retrospective (or weekly):
  - Global install: `npx skills check -g` then `npx skills update agent-orchestration -g` (add `-y` for non-interactive runs).
  - Project install: `npx skills check -p` then `npx skills update agent-orchestration -p`.
  - `orch.py check` also performs an offline staleness check on local skill lockfiles (`~/.agents/.skill-lock.json` and `./skills-lock.json`) and suggests updating when an install is older than 7 days.

## Contributing

To add or re-rate models, edit `skills/agent-orchestration/catalog.yaml` (scores per effort, `source`, retrieval date, `confidence`; `rating: unrated` when data is unavailable), run `python3 skills/agent-orchestration/scripts/orch.py check`, and open a PR. Keep personal quota data, emails, and private project names out of commits. Maintainers validate with `python3 tools/repo.py check`, verify PR bodies with `repo.py check-pr --body-file pr.md`, and release pending change fragments with `repo.py release`. `repo.py golden-diff` summarises snapshot changes (see `AGENTS.md`).

Run `python3 tools/repo.py perf` and paste its summary in the PR body. It interleaves seven samples per command (`--runs`) with the same fixtures and Python against `--base REF` (default `origin/main` when available). If the default ref is unavailable, it uses `tools/perf-baseline.json`. Pass `--baseline FILE` to select a file explicitly or `--record-baseline` to refresh it. The allowed increase is the larger of 20% (`--tolerance-percent`) and 10 ms (`--noise-ms`), capped by the 150 ms absolute budget (`--absolute-ms`). CI compares latency with the PR base.

Run `repo.py perf --suite` for slow-test timings and a 60 s wall budget (`--suite-seconds`). CI runs three partitions with a 90 s budget each and selects them with `--shard INDEX/COUNT` (default `1/1`). The `check-pr` line delta warns above +250 lines (`--orch-line-warning`).

Run `python3 tools/repo.py load --full` to inspect the [route map](tools/workflow-load.json).
It models representative branches with working Python and available tooling. Each estimate counts
the full entrypoint and the selected Markdown files or sections (including subsections), counting
overlapping lines once. The shared harness matrix is counted as one section. Extra branches,
dynamic assets, tool output, and conversation history are outside the estimate. Approximate tokens
round up at four characters per token.

Update the route map when a workflow changes its reading route. `check-pr` verifies that each
selection is reachable from the entrypoint or another selected section and prints signed deltas
between the merge base and committed head. A base that predates the map uses the head's map for
both estimates.

Run `python3 tools/repo.py behaviour` to replay the skill’s behavioural fixtures offline. The [behaviour evaluation guide](tests/fixtures/behaviour/README.md) covers fixtures and opt-in paired model runs.

Run `python3 tools/repo.py conformance` to replay versioned harness evidence offline. The [harness fixture guide](tests/fixtures/conformance/README.md) covers version checks and opt-in live capture.

## Standards followed

- [Agent Skills specification](https://agentskills.io/specification) (validated with `skills-ref`)
- [`skills` installer layout](https://github.com/vercel-labs/skills/blob/main/docs/creating-skills.md) (`skills/<name>/SKILL.md`)
- [Claude Code plugin marketplace format](https://code.claude.com/docs/en/plugin-marketplaces) (`.claude-plugin/marketplace.json`)
- Codex/agent plugin marketplace and UI metadata (`.agents/plugins/marketplace.json`, `skills/agent-orchestration/agents/openai.yaml`)

MIT licensed.
