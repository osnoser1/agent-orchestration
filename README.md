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
| `skills/agent-orchestration/scripts/orch.py` | **Optional**, stdlib-only Python 3.10+ helper (`probe`, `classify`, `select`, `launch`, `defer`, `followups`, `log`, `history`, `escalate`, `exhaust`, `status`, `failure`, `scope`, `land-check`, `policy`, `check`) | rarely |

## Install

Use the current [Node.js LTS](https://nodejs.org/en/about/previous-releases) for the installer, which itself needs Node.js 22.20 or later ([`skills`](https://github.com/vercel-labs/skills)).

```bash
npx skills add swarm-ax/agent-orchestration --skill agent-orchestration -g
npx skills update agent-orchestration
npx skills remove agent-orchestration
```

For project-level installs, omit `-g`.

| Harness | User-level path | Native install option | Config-dir override |
|---|---|---|---|
| Antigravity | `~/.gemini/antigravity/skills/` (or `~/.agents/skills/`) | Copy `skills/agent-orchestration/` or pass `-a antigravity` | — (project `.agents/skills/`) |
| Claude Code | `~/.claude/skills/` | `/plugin marketplace add swarm-ax/agent-orchestration` then `/plugin install agent-orchestration@agent-orchestration` | `CLAUDE_CONFIG_DIR` (symlink `~/.agents/skills/agent-orchestration` into `$CLAUDE_CONFIG_DIR/skills/`) |
| Codex CLI | `~/.agents/skills/` | `codex plugin marketplace add swarm-ax/agent-orchestration` then `codex plugin add agent-orchestration@agent-orchestration` (also ships `agents/openai.yaml`) | `CODEX_HOME` |
| Gemini CLI | `~/.gemini/skills/` (or `~/.agents/skills/`) | `gemini skills install` or pass `-a gemini-cli` | — (project `.gemini/skills/`) |
| T3 Code | Inherits linked provider harness skill paths | Uses each linked provider's skill install | Per-provider (`CLAUDE_CONFIG_DIR`, `CODEX_HOME`) |
| Others via `skills` | Harness-specific path managed by `npx skills` | `npx skills add swarm-ax/agent-orchestration --skill agent-orchestration -g -a <harness>` | Per-harness |

## Automatic quota tracking

Copy the example assets file (override the path with `$AGENT_ORCHESTRATION_ASSETS`):

```bash
mkdir -p ~/.config/agent-orchestration
curl -fsSL https://raw.githubusercontent.com/swarm-ax/agent-orchestration/main/skills/agent-orchestration/assets/assets.example.yaml \
  -o ~/.config/agent-orchestration/assets.yaml
```

For quota readings and errors, see [quota handling](skills/agent-orchestration/references/quota-errors.md).

*Manual fallback*: for facts no tool exposes (cancelling a plan, renewal dates, manual resets), tell the agent in plain language (e.g., `"I cancelled Codex, ends Nov 30"` or `"Claude reset"`); see `references/assets-updates.md`.

## Optional helper

Run `python3 skills/agent-orchestration/scripts/orch.py --help` for commands and their examples. Follow [the skill workflow](skills/agent-orchestration/SKILL.md) for the decision line and approval gates.

| Workflow | Commands (use `--help` for arguments) |
|---|---|
| Discover and dispatch | `orch.py policy`, `orch.py probe`, `orch.py check`, `orch.py classify`, `orch.py surface`, `orch.py select`, `orch.py launch`, `orch.py dispatch-check` |
| Quota and recovery | `orch.py status`, `orch.py exhaust`, `orch.py defer`, `orch.py followups`, `orch.py failure`, `orch.py severity`, `orch.py handback`, `orch.py digest`, `orch.py escalate`, `orch.py schedule-codex` |
| Verify and land | `orch.py scope`, `orch.py review-round`, `orch.py land-check`, `orch.py prod-check` |
| Supervise | `orch.py pause`, `orch.py resume`, `orch.py plan`, `orch.py plan-check`, `orch.py item`, `orch.py decide`, `orch.py board`, `orch.py worktrees`, `orch.py snapshot`, `orch.py tick`, `orch.py rebalance`, `orch.py report` |
| Measure and improve | `orch.py log`, `orch.py history`, `orch.py ledger-check`, `orch.py correct-identity`, `orch.py backlog`, `orch.py retro-check`, `orch.py runtime-evidence`, `orch.py usage`, `orch.py export-sessions` |

See the [command API](docs/cli-api.md) for structured output, mutation replay, and the isolated `orch.py hook` probe.

## Extending per repository

Configure [repository policy](skills/agent-orchestration/references/repo-policy.md#example) and validate it with `orch.py policy --check`. Keep user assets and durable plans outside git. See [policy precedence](skills/agent-orchestration/references/repo-policy.md#precedence).

## Improving the skill

For installation updates and retrospective findings, follow the [improvement workflow](skills/agent-orchestration/references/improvement.md).

## Ledger retention

Retention defaults to off. Upgrade all readers and writers sharing a ledger before enabling it. In the shared assets file, set `preferences.ledger.layout` to `split` and `preferences.ledger.retention_enabled` to `true`. Run `orch.py ledger-check` as usual. Each stream consolidates its oldest consecutive closed segments whose last modification was at least 90 days ago. Set `preferences.ledger.retention_days` to a positive whole number to override that window.

The rollup keeps every JSONL row, including its order and identifiers. This reduces the file count. Allow temporary disk space for a new copy of the previous rollup and eligible archives. Back up the entire ledger family together, including the `.order`, `.rollup` indexes and numbered rollups. Use a filesystem that supports atomic rename, file locks and directory fsync. After interruption, rerun the same check to finish cleanup. Set `retention_enabled` to `false` to stop future consolidation. Both layouts continue reading published rollups. Once a rollup exists, downgrading any client can hide history and reuse archive numbers even with retention off. Rollups and indexes are owner-only (0600).

Keep older ledgers separate. Inspect one with `orch.py history --ledger old.jsonl`. Copying older segments into a consolidated stream can conflict with archive numbers. Usage imports take original session data.

## Contributing

Prefer in-process calls for new tests. Keep a real subprocess smoke test for each CLI command and document why additional cases need a subprocess.

The required `validate` check runs repository rules on PRs. The merge queue runs the full Python suite and the Python compatibility job on the combined candidate. To run those jobs ahead of the queue or refresh suite weights, manually run the `validate` workflow on the candidate branch.

The [CI recovery workflow](.github/workflows/ci-recovery.yml) defaults to on. Set the repository variable `AO_PR_RECOVERY=off` to disable it. After a first failed run for a same-repository pull request, the pinned Swarmready adapter retries failed jobs once only when each failed step has recognized transient evidence and the PR head and run remain current. Ambiguous evidence counts as a functional defect. Merge groups remain with the merge queue. The pinned adapter is copied from the engine's Swarmready package; update its classifier, GitHub adapter, and license together with the dependency. The local contract test runs without network access. With every failed job's full log saved in `engine/`, run `pnpm -C engine exec swarmready-ci-classify --complete --signatures ../.github/swarmready/ci-recovery/signatures.json job.log` and pass additional log filenames as needed.

The repository's [additional signatures](.github/swarmready/ci-recovery/signatures.json) cover pnpm 12 metadata resolver network errors and registry `ERR_PNPM_FETCH_5xx` failures, selected Git and curl connection errors including curl exit 56, runner shutdown, exit 137, and an unavailable Node version. A bare `ERR_PNPM_META_FETCH_FAIL` is not enough to trigger recovery: the normal offline attempt can print it. A curl TLS handshake reset with exit 35 and the observed pnpm 12 tarball-only error, with its HTTP status on a separate cause line, are not recognized; jobs that time out before the failing step finishes also fail closed. The classifier does not infer intermittent failures from process-test timeouts or file flaky-test issues from pull requests. The aggregate `validate` failure can also prevent recovery when its failed step has no transient signature. Composite and container jobs and certain step names fail closed ([swarmready#307](https://github.com/swarm-ax/swarmready/issues/307)); some failure formats following a transient signature can cause one extra retry ([swarmready#308](https://github.com/swarm-ax/swarmready/issues/308)).

The automatic rerun counts as the one infrastructure retry. Agents must check `run_attempt` and skip further retries when `run_attempt >= 2`.

To add or re-rate models, edit `skills/agent-orchestration/catalog.yaml` (scores per effort, `source`, retrieval date, `confidence`; `rating: unrated` when data is unavailable), run `python3 skills/agent-orchestration/scripts/orch.py check`, and open a PR. Keep personal quota data, emails, and private project names out of commits.

Run `python3 tools/repo.py check --base origin/main` and the other checks in [AGENTS.md](AGENTS.md), then run `agentskills validate skills/agent-orchestration` (install `skills-ref`) and `npx skills add . --list`. The installer should list only `agent-orchestration`. Verify PR bodies with `python3 tools/repo.py check-pr --base origin/main --body-file pr.md`. Plan a release from pending change fragments with `python3 tools/repo.py release`.

Run an authorized `python3 tools/repo.py release --publish` as a background job when the GitHub default branch uses a merge queue. It opens the release PR, enqueues its verified head once required checks pass, and tags and publishes the merged commit. If changes ahead invalidate the release inputs and cause an ejection, it cuts and queues a replacement. If a required check fails after the default branch moved past the release PR's base, or the PR was closed before the run started, it replaces the PR in the same pass; a close during the run stops it, and a check that still fails on the same base needs the cause fixed first. Fragments added ahead remain pending for the next release.

For release PRs, `tools/versions.json` configures an optional suite-weight refresh under `release`: `weight_refresh` defaults to `true` and can be set to `false` to disable it; `weight_threshold_seconds` defaults to `0.5` and requires the absolute predicted maximum shard CPU change to exceed that value. The prediction uses the CI shard policy by default. A change in computed shard count also triggers a refresh. Set `weight_shards` to a positive integer to compare both weight files at that fixed count. A cut selects the latest successful merge-group run whose head is the cut, from the latest 100 runs. It fetches that run's logs to calculate the change, records the run ID and prediction in the release PR, and skips with an advisory on missing data or errors. A recut repeats the selection against its new base. The log download is necessary before the threshold can be evaluated.

The command has a 900-second wait budget by default. Use `--wait-seconds N` to change the budget or `--wait-seconds 0` to skip waiting. Follow the final `action:` line from the same clone. The command stores progress in the local Git setting `orchestration.activeRelease`, reuses the PR, tag and release when present, and retries once after an unrelated merge-group check failure. After publication, the final line reports any fragments that landed ahead and their highest bump level.

On branches without a merge queue, land the release PR through the repository's usual route, update your checkout and rerun `release --publish` to tag and publish.

The suite CPU advisory in `python3 tools/repo.py check --base origin/main` reports the cost of added unittest methods. It uses recorded weights where available. With `suite_cpu.measure` set to `auto` (the default), local checks run unweighted additions once with shared unittest fixtures and account for reaped subprocesses. GitHub Actions uses recorded weights or the median and labels its result `estimated (CI)`. Set `suite_cpu.measure` to `off` in `tools/versions.json` to disable local execution and print the manual measurement command.

Set `suite_cpu.warning_seconds` (default 3 s CPU) and `suite_cpu.measure_timeout_seconds` (default 60 s wall time) in the same policy. Locally skipped tests and mixin-only definitions are listed at 0 s. Test failures leave the other measurements available. The advisory prints a replay command with a temporary home for unmeasured additions. Recorded per-test weights exclude shared class and module fixtures. Edited tests and identical moves show their recorded cost separately. The detector compares methods defined on top-level classes. Edits to shared fixtures, inherited copies of methods, and generated cases fall outside the estimate.

For a CLI latency investigation, run `python3 tools/repo.py perf` and include the relevant timings in the PR. Run `repo.py perf --suite` for test timings. It reports unweighted discovered tests and warns above 20; override that threshold with `--missing-weight-warning N`. Refresh the CI CPU weights from a successful full `validate` run for the commit being measured. Use `python3 -I tools/performance.py --record-weights-from-ci RUN_ID` from the repository root and review `tools/suite-weights.json`. The `--record-weights` fallback records local CPU seconds; do not commit those as the CI weight contract.

Run `repo.py unit-shards --all` for the full unit matrix or `repo.py unit-shards --base origin/main` for the PR matrix. Add `--with-count` to include the computed count or `--run` to execute the matrix with the 90 s CPU budget per shard. The selector sizes the matrix using the estimated CPU of discovered tests, rounds up, and clamps the count to its configured range. Override `unit_shards.target_seconds` (55), `unit_shards.min_count` (4), or `unit_shards.max_count` (64) in `tools/versions.json`. Unweighted tests use their module's median or the suite median, with a 4 s estimate for behaviour cases. Set `unit_shards.unweighted_test_seconds` to use a fixed estimate for every unweighted test. The target must be positive and below 90 s. The count must fit the GitHub Actions limit of 256 matrix jobs.

When the count exceeds the runner pool's concurrency ([20 standard runners on GitHub Free](https://docs.github.com/en/actions/reference/limits#job-concurrency-limits-for-github-hosted-runners)), excess shards wait in the queue, increasing wall time while each shard keeps its 90 s CPU budget. If the cap binds, CI warns with the estimated mean CPU per shard. If sizing fails, CI warns and uses all 24 fallback shards. The aggregate check requires the complete matrix on full runs.

PR selection shares the estimates and partition with the unit jobs. It follows static Python imports transitively, including relative imports. Skill scripts that load modules dynamically, policy Markdown, changelogs, fixtures, shared test infrastructure, unmapped code, and selection errors use the full matrix. README, Markdown under `docs/`, and ordinary skill reference Markdown use an empty matrix when they are the only changed files.

On pull requests, `repo-rules-check` and `gate-fuzz` run in parallel and `validate` requires both jobs to succeed. Fuzz findings are advisory. On merge-group and manual runs, `validate` requires repository rules to pass and expects `gate-fuzz` to be skipped.

The CLI performance workflow runs daily at 05:17 UTC on `main`. It compares the CLI against the latest release tag on the first-parent history and fails if a latency guard trips. For a pre-merge check, run the workflow manually on the candidate branch and set its base input (default `origin/main`), or run `python3 tools/repo.py perf --base REF` locally.

The performance guard measures selection on 200,000-row ledgers with warmed caches, including a single active file that grows between reads. For ledgers that have always used a single stream, selection stores archive and active-file summaries together in `<ledger-path>.selection-cache.json`. The reader resumes after the last cached newline when the active file identity and both byte anchors agree. The reader rescans the active file on the 32nd cached read, when the last full scan is over 24 hours old, or when the clock goes backwards. After external edits that mix middle-of-file rewrites with growth, delete `<ledger-path>.selection-cache.json` to force an immediate rebuild. Use `AO_LEDGER_CACHE=0 orch.py select …` with your usual arguments to bypass cache reads and writes for one run.

Run `repo.py lint` for Ruff and repository lint rules. Add `--base origin/main` to reject relaxed lint settings and report new duplicate top-level names. Run `repo.py lint --update-baseline` after shrinking an oversized file. When deleting an excepted file, remove its entries from `tools/lint-limits.json` and `ruff.toml`.

Use `repo.py behaviour` for offline behavior probes and `repo.py conformance` for harness evidence. Compare review decisions in the working tree with `python3 tools/repo.py gate-diff --base origin/main` using [gate stories](tests/fixtures/gate-stories/README.md). Run `repo.py gate-fuzz --base origin/main` to generate variations for changed review rules and shrink the first counterexample. Run `repo.py golden-diff` when snapshots change. Update the [route map](tools/workflow-load.json) when a reading route changes and compare it with `repo.py load --full`.

### TypeScript development

See [TypeScript tooling](docs/typescript.md) for worktree setup and source-mode checks.

### Python concurrency contract

Run `nice -n 19 python3 -m unittest tests.test_concurrency_contract tests.test_concurrency_recovery` on POSIX. The suite uses an isolated temporary home, synthetic repositories, and local files. `AO_CONCURRENCY_TIER` defaults to `pr` (8 writers, 3,200 historical rows). Set it to `nightly` (32 writers, 32,000 rows) or `weekly` (128 writers, 320,000 rows) to match the scheduled CI tiers. Two concurrent cache readers join each burst and seeded Poisson workload. Writers regroup before each shared resource, and a separate two-writer test checks that each lock blocks a competing process before the first write commits. Every tier also checks 3, 30, 100, and 300 repository plans through board, tick, retro, and release recipient discovery.

The sustained contention case forces a conflicting append after each optimistic scan. With the default settings the writer must finish within 30 seconds and at most two optimistic attempts. Writers recheck up to 64 KiB of new rows for relevant changes before retrying. If every attempt conflicts, the writer takes both locks for the final scan and commit. The burst and Poisson workloads still require zero full-history scans under lock.

Run `nice -n 19 python3 -m tests._projected_load` to measure single-writer ledger costs and print section 7 projections. It uses the same `AO_CONCURRENCY_TIER` override (default `pr`). Every tier measures a 220,591-row fixture with 8 writer IDs and 3 repositories. Nightly and weekly also measure a 500,000-row sample with 32 writer IDs and 30 repositories. After measuring, nightly streams the full 2,000,000-row fixture and weekly streams 20,000,000 rows with 128 writer IDs and 300 repositories. Add `--generate-only` to time and size just the selected tier's full fixture. Fixtures live in a fresh temporary directory and are removed afterwards.

The dedup and usage probes time a recent duplicate and an unseen key (the `_miss` phases). For continuity the projection scales both linearly from the largest sample, a conservative estimate for hits in the bounded tail. New keys can require a full scan outside the lock. The serial burst estimate multiplies each phase's per-writer cost by the target writer count. Treat these estimates as input to the shard lead-time decision. The output includes a same-host fsync and Python startup calibration. The workflow logs telemetry and uploads zero artifacts.

A release dry run prints signed CLI latency deltas against the previous release tag on the same host. It takes three timing samples per command per revision after a warmup. Use `python3 tools/repo.py release --perf-runs N` to change the sample count, or set it to zero to skip the measurement.

Each run reports fsync p50/p95, Python startup p95, host load, workload wall time, and lock wait, hold, and commit p95. Python startup p95 is the latency unit. Fsync timings are diagnostic. Ledger wait and commit ceilings are 4 and 5 units per writer per fixture multiplier, and the ledger hold ceiling is 12 units per fixture multiplier. Plan and asset wait and commit ceilings are 12 and 14 units per writer, and their hold ceiling is the greater of 12 and the writer count. Each wall-clock ceiling has a 1 second floor for scheduler delays and is capped at 75% of the phase timeout. Row counts under lock and the ledger fsync count are separate hard assertions. Repo checks reject new direct ledger scans under write locks.

The tiers use 60, 180, and 600 second per-phase process timeouts, respectively. Startup p95 at or above 25 or 50 milliseconds raises those timeouts by 1.5× or 2×. Passing phases over 35% of their timeout print a warning. The scheduled workflows run Monday through Saturday for the nightly tier and Sunday for the weekly tier. Select a tier for a manual run through the workflow dispatch input.

## Standards followed

- [Agent Skills specification](https://agentskills.io/specification) (validated with `skills-ref`)
- [`skills` installer layout](https://github.com/vercel-labs/skills/blob/main/docs/creating-skills.md) (`skills/<name>/SKILL.md`)
- [Claude Code plugin marketplace format](https://code.claude.com/docs/en/plugin-marketplaces) (`.claude-plugin/marketplace.json`)
- Codex/agent plugin marketplace and UI metadata (`.agents/plugins/marketplace.json`, `skills/agent-orchestration/agents/openai.yaml`)

MIT licensed.
