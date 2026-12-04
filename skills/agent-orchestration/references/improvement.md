# Improvement loop and retrospectives

Use the local decision ledger to turn orchestration friction observed during retrospectives into upstream fixes on `osnoser1/agent-orchestration`. Route all skill changes upstream and pull them back via `npx skills update` rather than patching installed copies inside consumer repositories.

## Decision ledger (`scripts/orch.py log`)

`orch.py log` appends one JSON line per delegation to `ledger.jsonl` next to `assets.yaml` (`~/.config/agent-orchestration/ledger.jsonl`, or beside `$AGENT_ORCHESTRATION_ASSETS` / `--assets`).

Log twice per delegation:
- **At selection** (Step 3): `python3 scripts/orch.py log --event select` with the selection flags from `log --help`, `--surface subagent|conversation`, `--role`, and `--rubric`. Populate `--requested` and `--effective` from the post-dispatch check (`references/harnesses.md`). Pass `--provisional` when the work runs below its required tier (`below_tier: proceed` or `ui_fallback: proceed`).
- **At completion or failure** (Step 5 / 6): add `--event complete --outcome ok|failed|quota|stall|rework --findings <n>` (orchestrator: also `--unflagged <n>`, counting only brief or plan gaps, `references/escalation.md`), and for a failed child `--failure-class quota|infra|refusal|context-cap|tool|unknown` (`orch.py failure` prints these flags); `complete` inherits `--complexity`, `--risk`, `--provider`, `--model`, `--effort` (and `surface`, `rubric`) from the attempt's `select` when repo, `--ref`, and `--role` match so only `--ref`, `--role`, `--outcome`, `--findings`, and `--failure-class` are needed, and `log` warns on incomplete rows (`quota` infers `failure_class: quota`; `failed`/`stall` without `--failure-class`, `complete` without an earlier `select`, and `select` without `--requested`/`--effective` emit `warning:` lines). With no matching select, `complete` keeps supplied fields, sets `select_missing`, and uses the supplied role or `unknown`. Log one final `complete` per attempt, after the review gate (a re-review after fixes starts a new attempt with a new `select`). Record interim [early implementer handbacks](escalation.md) by run ID.

For opted-in terminal runs, [capture usage](usage.md#capture) alongside the completion. Use the same capture for each completed orchestrator turn.

Pass the same `--ref <item>` on every log of an item: `orch.py failure` counts retries from it, and `scripts/orch.py history [--ref <item>] [--last N] [--role implementer|reviewer|orchestrator]` prints one line per item and role (model, reviewer, outcome, findings, provisional, pending follow-ups, non-implementer `role`, and `effective differs` on mismatch) for which-model and which-reviewer questions; `--role` filters to that role. A `select` resets only its own role's attempt, so log reviewers and orchestrators under the item's `--ref` with their `--role`.

Each line records `ts`, `event`, and the flags given: `repo` as a basename only (paths are stripped), `ref` slugified as a short item label such as `PR-42` (never a path), `role` defaulting to `implementer` (older entries without it count as `implementer`), `rubric` as the six-key object from `orch.py classify`, `failure_class` (`orch.py failure` counts retries from it, `references/supervision.md`), and `requested`/`effective` (accepted as `provider:model@effort` or `provider/model @ effort`, stored as `provider:model-id@effort` with the provider id verbatim, as assets.yaml and the harness spell it), plus `mismatch: true` when the exact provider instance, catalog model, or effort differs (also printed as a `warning:` line). Keep prompts, source code, secrets, full paths, and personal data out of the ledger.

Run `log` from the target checkout or pass `--repo-dir DIR`. The canonical name comes from `--repo`, repo policy `Repo-name`, the Git origin, or the Git common directory, in that order. Supply a canonical name or a configured alias when Git inference yields a worktree label. If inference fails for friction, `log` records `repo: unknown` and prints a note. Map legacy names in `preferences.ledger.repo_aliases` (default `{}`), then run `scripts/orch.py ledger-check --migrate`. Completions inherit selection fields from the canonical repo or a mapped alias.

Run `scripts/orch.py ledger-check` for a standalone audit and follow its `action:` line. It flags unmatched selects outside active threads, known dispatches or completions missing selects, and suspicious repo names. Queued threads can account for a selection awaiting dispatch.

Set `preferences.ledger.rotate_bytes` (default `0`, disabled) to archive the active JSONL file once it reaches that size during `scripts/orch.py ledger-check`. Keep its numbered `.archive-*` siblings alongside it. The ledger commands read them in order and preserve row numbers for retro claims and filings.

Daily counts compare total and friction rows against the prior date at the same local time. The `preferences.ledger` defaults are `daily_min_ratio: 0.5` (0 disables), `daily_min_baseline_rows: 20` per metric, and `daily_timezone: local` (an IANA name also works). Pass `--repo-dir DIR` for typed `Ledger` overrides. Use `--repo NAME` to scope the rows.

`orch.py escalate` adds one `event: escalate` row per escalation (`role`, `ref`, `from`, `to` as `provider:model-id@effort` with the provider id verbatim, compared ignoring case and `_`/`-`, `cause`, and `findings` when given; `references/escalation.md`); `history` lines skip these rows.

## Friction and the retro loop

Reach this section when a child reports obstacles, a delegation or child fails (`SKILL.md` Step 6), the owner corrects you, a batch closes, or issues labelled `retro` arrive.

1. **Log friction**: use `scripts/orch.py failure "<error>" --ref <item>` for tool and worker failures, including failed dispatches. It records the hash and a redacted excerpt of the first non-blank line (up to 160 characters). It maps `infra` to `no-ops`, `tool` to `tool-economy`, and `refusal` to `refusal`. Use `scripts/orch.py log --event friction --ref <item> --note "<one line>"` for each other obstacle or owner correction. Pass `--repo <name>` outside its checkout, `--category <slug>`, and `--severity P0|P1|P2|P3` when known. Defaults are `preferences.ledger.friction_default_category: unknown` and `friction_default_severity: P3`, with same-repo `Ledger` overrides.
   Categories are `navigation`, `automated-checks`, `coding-standards`, `agents-md`, `tool-economy`, `no-ops`, `information-access`, `refusal`, and `unknown`. `instructions` is an alias for `agents-md`. For an unrecognized category, follow the suggested `action:` or choose the best fit from the printed list. Summarize the friction without paths, secrets, or prompts.
2. **Check at batch close**: run `python3 scripts/orch.py retro-check --repo <name>` and follow its `action:` line for the retro decision, recent ledger gaps, and daily drops. Use the reported `unknown` share to identify rows that need a category when grouping evidence for filing. Use `--repo-dir DIR` for policy in another checkout. Without Python, skip a live start (under 6 h) and run for 3 new unlinked friction rows after the last completed retro, or immediately for an eligible severe row. The gap between starts defaults to 6 h (`preferences.retro.min_gap_hours`, 0 disables). `preferences.retro.bypass_severity` defaults to `high` (P0/P1).
3. **Run the retro**: use [the current retro prompt](../assets/retro-prompt.md) in a fresh session for each scheduled run where supported (T3 Code uses `freshSession: true` and `bindToCurrentThread: false`). The prompt applies the start and claim guard in every harness. File one issue per verified group with evidence, fix, and `retro` and `retro:<lane>` labels. An `upstream` tracking issue needs owner approval before upstream filing.
4. **Dispatch the issues**: run `python3 scripts/orch.py retro-check --repo <name> --dispatch <issue>` right before each start, after any required lane approval. Follow its `action:` line and include the publish lane in the brief. Filing and dispatch share a rolling cap of 3 groups (`preferences.retro.max_groups_per_day`). Use the same issue ref at filing and dispatch so the group counts once. Then use the lane's landing authority:

   | Lane | Publish and land |
   |---|---|
   | `auto-land`, `review-land` | Land after a clean cross-family review and the lane re-check below. |
   | `pr-only` | Label the PR `hold` as it is published, keep it out of the landing queue, and stop at a ready PR. |
   | `confirm` | Dispatch after one owner approval; publish its PR like `pr-only`. |
   | `upstream` | After one owner approval on the tracking issue, file upstream (below). |

   A `hold` PR merges only on its own owner authorization; the dispatch approval covers the work, and the merge needs a separate one.

   **Lane re-check**: before queueing or merging an `auto-land` or `review-land` PR, run the repo's `Retro land` command (`references/repo-policy.md`) with the label's lane on the exact SHA you will queue or merge. Queue or merge only on a valid result for that SHA: it names one of the five lanes and the verifier to apply, and you apply both. The stricter lane wins (`auto-land` < `review-land` < `pr-only` < `confirm` < `upstream`), and a result stricter than the label holds the PR for the owner. Any other outcome (the command fails, the lane is missing or unknown, the verifier is missing, or the SHA changes after it ran) blocks queueing and merge: label the PR `hold` and re-run the check on the final SHA. In a repo without a `Retro land` line, treat these PRs as `pr-only`. The re-check is one more gate beside the pre-landing checklist and `orch.py land-check`.

   Triage the out-of-scope issues children filed (`references/brief-template.md`) into the next batch.

*Done when*: friction is logged, each batch close passed `retro-check`, and each retro has a claim with linked issues and retained deferred rows. Each dispatch passed `retro-check --dispatch`. Lands passed the lane re-check on their final SHA. `pr-only` and `confirm` PRs stopped ready with `hold`, and out-of-scope issues sit in the next batch.

## Calibrating the default ladder

`scripts/orch.py history --role <role> --by model,effort` prints one line per `provider:model@effort` of that role: items, rework rate, average findings (plus unflagged findings for the orchestrator), escalations away from it, and cost class. After about 10 runs per combination and role:

- **Lower the start rung** when its rework rate (and, for the orchestrator, unflagged findings) stays near 0.
- **Raise it** when rework exceeds about 30% or escalations from it are frequent.

Apply an orchestrator change in `preferences.orchestrator.defaults` or `ladder`; for a worker combination, record the evidence in the model's catalog `notes` and file it as a wrong model/effort choice (below). Turn on `preferences.orchestrator.phase_effort` once the orchestrator's combinations reach those 10 runs (`references/orchestrator.md`). This is calibration against budget in the spirit of [RouteLLM](https://github.com/lm-sys/RouteLLM) and C3PO; learned routers stay out of scope.

## Filing retrospective findings upstream

During a consumer repo's retrospective (`retro` / `retro-dispatch`), inspect recent ledger rows for that repo, including archives when rotation is enabled and draft an upstream issue on `osnoser1/agent-orchestration` using `.github/ISSUE_TEMPLATE/retro-finding.md` (the `upstream` lane: filed only after the owner approves its tracking issue) for any of these categories:

- **Wrong model/effort choice**: tier floor, effort knee, or ranking picked an underpowered or wasteful worker.
- **Quota surprise**: probe missed a limit, reset parsing failed, or threshold triggered too late.
- **Stalled child**: unhandled harness stall or wakeup failure.
- **Brief gap**: recurring omission in `references/brief-template.md` or repo-policy forwarding.
- **Missing harness quirk**: undocumented CLI flag, option key, or behavior in `references/harnesses.md`.
- **Unrated model**: model missing scores or outdated benchmark data — open a PR updating `skills/agent-orchestration/catalog.yaml` with `python3 skills/agent-orchestration/scripts/orch.py check` passing.

Include the relevant ledger rows as evidence (still free of secrets, prompts, or private code).

Answer the template's **Generality** question with the rule for other provider and subscription mixes. Use placeholders for accounts and plans.

When filing an upstream finding, propose an enforceable fix (an `orch.py check` rule, a test, CI, or a pinned rule in `osnoser1/agent-orchestration`) before a wording change.

## Keeping installs current

| Install scope | Check for updates | Update |
|---|---|---|
| Global (`~/.agents/.skill-lock.json`) | `npx skills check -g` | `npx skills update agent-orchestration -g` |
| Project (`./skills-lock.json`) | `npx skills check -p` | `npx skills update agent-orchestration -p` |

Add `-y` to `npx skills update` for non-interactive runs.

- **Cadence**: the user or retro runner checks and updates at the start of every retrospective (or weekly).
- **Offline staleness reminder**: `python3 scripts/orch.py check` reads local skill lockfiles without making network calls and prints an update suggestion when `agent-orchestration` is older than 7 days.
