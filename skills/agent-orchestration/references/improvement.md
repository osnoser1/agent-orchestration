# Improvement loop and retrospectives

Use the local decision ledger to turn orchestration friction observed during retrospectives into upstream fixes on `osnoser1/agent-orchestration`. Route all skill changes upstream and pull them back via `npx skills update` rather than patching installed copies inside consumer repositories.

## Decision ledger (`scripts/orch.py log`)

`orch.py log` appends one JSON line per delegation to `ledger.jsonl` next to `assets.yaml` (`~/.config/agent-orchestration/ledger.jsonl`, or beside `$AGENT_ORCHESTRATION_ASSETS` / `--assets`).

Log twice per delegation:
- **At selection** (Step 3): `python3 scripts/orch.py log --event select` with the selection flags from `log --help`, `--surface subagent|conversation`, `--role`, `--rubric`, and `--repo <name>`; populate `--requested` and `--effective` from the post-dispatch check (`references/harnesses.md`), and pass `--provisional` only when the work runs below its required tier (`below_tier: proceed` or `ui_fallback: proceed`), never for a tentative plan-named model
- **At completion or failure** (Step 5 / 6): add `--event complete --outcome ok|failed|quota|stall|rework --findings <n>` (orchestrator: also `--unflagged <n>`, counting only brief or plan gaps, `references/escalation.md`), and for a failed child `--failure-class quota|infra|context-cap|tool|unknown` (`orch.py failure` prints these flags); `complete` inherits `--complexity`, `--risk`, `--provider`, `--model`, `--effort` (and `surface`, `repo`, `rubric`) from the attempt's `select` when `--ref` and `--role` match so only `--ref`, `--role`, `--outcome`, `--findings`, and `--failure-class` are needed, and `log` warns on incomplete rows (`quota` infers `failure_class: quota`; `failed`/`stall` without `--failure-class`, `complete` without an earlier `select`, and `select` without `--requested`/`--effective` emit `warning:` lines). Log one `complete` per attempt, after the review gate (a re-review after fixes starts a new attempt with a new `select`).

Pass the same `--ref <item>` on every log of an item: `orch.py failure` counts retries from it, and `scripts/orch.py history [--ref <item>] [--last N] [--role implementer|reviewer|orchestrator]` prints one line per item and role (model, reviewer, outcome, findings, provisional, pending follow-ups, non-implementer `role`, and `effective differs` on mismatch) for which-model and which-reviewer questions; `--role` filters to that role. A `select` resets only its own role's attempt, so log reviewers and orchestrators under the item's `--ref` with their `--role`.

Each line records `ts`, `event`, and the flags given: `repo` as a basename only (paths are stripped), `ref` slugified as a short item label such as `PR-42` (never a path), `role` defaulting to `implementer` (older entries without it count as `implementer`), `rubric` as the six-key object from `orch.py classify`, `failure_class` (`orch.py failure` counts retries from it, `references/supervision.md`), and `requested`/`effective` (accepted as `provider:model@effort` or `provider/model @ effort`, stored as `provider:model-id@effort` with the provider id verbatim, as assets.yaml and the harness spell it), plus `mismatch: true` when `effective` differs from `requested` ignoring provider case and `_`/`-` spelling (also printed as a `warning:` line). Keep prompts, source code, secrets, full paths, and personal data out of the ledger.

`orch.py escalate` adds one `event: escalate` row per escalation (`role`, `ref`, `from`, `to` as `provider:model-id@effort` with the provider id verbatim, compared ignoring case and `_`/`-`, `cause`, and `findings` when given; `references/escalation.md`); `history` lines skip these rows.

## Friction and the retro loop

Reach this section when a child reports environment obstacles, a harness or tool fails, the owner corrects you about the environment, a batch closes, or issues labelled `retro` arrive.

1. **Log friction**: one row per environment obstacle in a child's `## Obstacles / not verified`, per harness or tool failure, and per owner correction about the environment:
   `python3 scripts/orch.py log --event friction --repo <name> --ref <item> --category <slug> --severity P0|P1|P2|P3 --note "<one line>"`
   `--category` takes the `retro` skill's seven categories: `navigation`, `automated-checks`, `coding-standards`, `agents-md`, `tool-economy`, `no-ops`, `information-access`. The note follows the ledger rules above.
2. **Check at batch close**: when a batch closes, run `python3 scripts/orch.py retro-check --repo <name>` for each repo the batch touched and follow its `action:` line (without Python: a retro at 3 new friction rows since that repo's last `retro` row, or at any P0/P1).
3. **Run the retro in a fresh session**: on a clean worktree of the repo at origin/main, scoped to threads and ledger rows since the last retro (T3 Code: start the repo's on-demand scheduled retro task with `run_scheduled_task_now`), so the orchestrator's own context stays out of it. The repo's `retro-dispatch` files one GitHub issue per verified group, labelled `retro` and `retro:<lane>`, with the probe, evidence, proposed fix, and group JSON; it drafts `upstream` groups and holds them for the owner. The run ends with `python3 scripts/orch.py log --event retro --repo <name>`.
4. **Dispatch the issues**: take each `retro` issue through Steps 2–5 like any other work, at most 3 groups per repo per day, with its lane as the landing authority:

   | Lane | Landing |
   |---|---|
   | `auto-land`, `review-land` | Land after a clean cross-family review and the lane re-check below. |
   | `pr-only` | Leave a ready PR labelled `hold`, outside the landing queue. |
   | `confirm` | Dispatch after one owner approval; its PR is labelled `hold` like `pr-only`. |
   | `upstream` | Hold for one owner approval. |

   **Lane re-check**: before landing, run the repo's `Retro land` command (`references/repo-policy.md`) with the label's lane on the PR's final HEAD and apply the lane and verifier it returns. The stricter lane wins (`auto-land` < `review-land` < `pr-only` < `confirm` < `upstream`); a result stricter than the label holds the PR for the owner. In a repo without a `Retro land` line, treat `auto-land` and `review-land` PRs as `pr-only`. A `hold` PR merges only on its own owner authorization; the dispatch approval does not cover the merge.

   Triage the out-of-scope issues children filed (`references/brief-template.md`) into the next batch.

*Done when*: every environment obstacle, tool failure, and owner correction has a friction row; `retro-check` ran for each repo of the closed batch; any retro it called for ran in a fresh session and logged `event: retro`; each `retro` issue is dispatched within the daily cap or held by its lane, and every landed one passed the lane re-check on its final HEAD; and children's out-of-scope issues sit in the next batch.

## Calibrating the default ladder

`scripts/orch.py history --role <role> --by model,effort` prints one line per `provider:model@effort` of that role: items, rework rate, average findings (plus unflagged findings for the orchestrator), escalations away from it, and cost class. After about 10 runs per combination and role:

- **Lower the start rung** when its rework rate (and, for the orchestrator, unflagged findings) stays near 0.
- **Raise it** when rework exceeds about 30% or escalations from it are frequent.

Apply an orchestrator change in `preferences.orchestrator.defaults` or `ladder`; for a worker combination, record the evidence in the model's catalog `notes` and file it as a wrong model/effort choice (below). Turn on `preferences.orchestrator.phase_effort` once the orchestrator's combinations reach those 10 runs (`references/orchestrator.md`). This is calibration against budget in the spirit of [RouteLLM](https://github.com/lm-sys/RouteLLM) and C3PO; learned routers stay out of scope.

## Filing retrospective findings upstream

During a consumer repo's retrospective (`retro` / `retro-dispatch`), inspect recent `ledger.jsonl` lines for that repo and draft an upstream issue on `osnoser1/agent-orchestration` using `.github/ISSUE_TEMPLATE/retro-finding.md` (the `upstream` lane: held for the owner) for any of these categories:

- **Wrong model/effort choice**: tier floor, effort knee, or ranking picked an underpowered or wasteful worker.
- **Quota surprise**: probe missed a limit, reset parsing failed, or threshold triggered too late.
- **Stalled child**: unhandled harness stall or wakeup failure.
- **Brief gap**: recurring omission in `references/brief-template.md` or repo-policy forwarding.
- **Missing harness quirk**: undocumented CLI flag, option key, or behavior in `references/harnesses.md`.
- **Unrated model**: model missing scores or outdated benchmark data — open a PR updating `skills/agent-orchestration/catalog.yaml` with `python3 skills/agent-orchestration/scripts/orch.py check` passing.

Include the relevant `ledger.jsonl` lines as evidence (still free of secrets, prompts, or private code).

When filing an upstream finding, propose an enforceable fix (an `orch.py check` rule, a test, CI, or a pinned rule in `osnoser1/agent-orchestration`) before a wording change.

## Keeping installs current

| Install scope | Check for updates | Update |
|---|---|---|
| Global (`~/.agents/.skill-lock.json`) | `npx skills check -g` | `npx skills update agent-orchestration -g` |
| Project (`./skills-lock.json`) | `npx skills check -p` | `npx skills update agent-orchestration -p` |

Add `-y` to `npx skills update` for non-interactive runs.

- **Cadence**: the user or retro runner checks and updates at the start of every retrospective (or weekly).
- **Offline staleness reminder**: `python3 scripts/orch.py check` reads local skill lockfiles without making network calls and prints an update suggestion when `agent-orchestration` is older than 7 days.
