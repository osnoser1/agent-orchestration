# Batching, durable state, and supervision loop

Reach this file when coordinating multiple work items, acting on a child's completion or blocker, refreshing a large orchestrator context, supervising non-notifying children, deferring work after a user hold or a `defer`/`select` hold, retrying a failed child, or replacing one.

## Conflict-aware batching

Before launching items in parallel, compare each item's expected target paths, modules, schemas, lockfiles, and shared entrypoints:

1. **Detect overlap**: when repo policy (`references/repo-policy.md`) or repo scripts provide overlap tooling, run that tool; otherwise compare target paths and coupled modules directly.
2. **Partition into batches**:
   - **Independent items** (disjoint target areas) run in parallel in the current batch, by default at most two children per quota pool at once (a user or repo instruction may change the cap) so one batch does not drain a pool; place the rest on other pools or in the next batch. Treat a full pool as a batch cap rather than a quota wait: run `scripts/orch.py defer --ref <item> --pool-busy <pool>=<n> --pool-cap <cap>` with the selection arguments — it queues when `select`'s pool is at cap and no free pool gives an equally good pick — and follow its `action:` line.
   - **Overlapping items** (touching the same files or coupled module) run sequentially across ordered batches. Keep dependent items queued in durable state and launch each one only after the earlier item lands (or its branch becomes the dependent item's base).

*Done when*: every item sits in a batch, overlapping items are ordered across batches, each batch's independent items stay within the pool cap, and items whose `select` pool is at cap with no equally good free pool are queued for the next batch via `defer --pool-busy`.

## Deferred launch

Apply this flow on a user hold or a `scripts/orch.py defer` / `scripts/orch.py select` action of `hold until` or `queue only this step`:

1. **User hold**: record the `resume` follow-up through `defer`:
   `python3 scripts/orch.py defer --ref "<batch-or-task-ref>" --user-hold --needs "provider:<provider-id>/<tier-or-model>" --after <reset_or_renews + 2m>`
   (or `provider:<provider-id>/<group-name>/<tier>` on grouped providers; add `--on-recovery` when the provider or group is exhausted so it fires on early recovery). When `defer` or `select` already printed `hold until`, its `resume` follow-up is recorded.
2. When the harness supports delayed scheduling (`Scheduled resume` in `references/harnesses.md`), schedule one wakeup at `reset_or_renews + 2m` to launch the batch; otherwise report the renewal timestamp to the user.
3. Clear the entry with `python3 scripts/orch.py followups --done "<batch-or-task-ref>"` once the batch launches.

**Short quota reset (`queue only this step`)**: use the printed retry time and the recorded `resume` entry for this step's `--ref`. Keep the other work running. At wakeup, probe again and rerun selection for the step with the same inputs. Without a scheduler, keep it queued for the next supervision tick or report the retry time. Clear the entry when the step starts.

*Done when*: the held item or queued step has a `resume` entry and a retry is scheduled, tracked by the tick, or reported. Clear the entry once the item or step starts.

## Durable orchestration state

Store multi-item batch and staged-run state in a user-local plan file (such as `~/.config/agent-orchestration/plans/<slug>.md`; keep it outside the target repository and public trackers), and keep a short state summary in the orchestrator's own context. Keep the harness's live thread status in the sibling `<slug>.threads.json` snapshot described under [Supervision loop](#supervision-loop). This applies whether the children notify or not.

Keep the plan file a snapshot, not a log: a `## Current state` section rewritten in place (about 150 lines), with dated history appended to `<slug>.log.md` next to it. After each refresh, run `scripts/orch.py plan-check <plan file>` and follow its `action:` line.

Carry everything required to resume cold after context compaction or a new session:

1. **Provider quota snapshot**: current status, `used_percent`, and `resets_at` from `scripts/orch.py probe`.
2. **Batch-relevant preferences**: active `assets.yaml` settings (`ui_fallback`, `below_tier`, `new_conversations`, `design_checkpoints`, `evidence`), repo policy lines (`references/repo-policy.md`), and user instructions for the batch.
3. **Open children**: each active child's ID/link, role, `provider / model @ effort`, target paths, worktree path, branch, base ref, size budget and `--expect` globs from its brief (the tick's `scope` inputs), latest status, and for children staged under `below_tier: stage` the current phase, the Phase 2 target model, and the scheduled double-check time (`references/fallbacks.md`).
4. **Approved checkpoints**: concrete design or scope decisions the user already approved (`references/verification.md`), so resumed sessions reuse the recorded approval directly.
5. **Remaining batches**: ordered pending batches with their conflict dependencies and briefs, or the user-local plan file path holding them.
6. **Supervision handles**: the orchestrator's thread ID, the supervision schedule's ID, the orchestrator's `coordination` score and discovered `--available` pairs (or the capabilities file), and the latest quota-stopped orchestrator `runId` with its state (`pending` plus the `exhaust` decision, or `processed`), so a tick runs `exhaust --self` once per stop and survives `freshContext`. Keep the recovered input IDs and outcomes from [quota recovery](orchestrator.md#orchestrators-own-quota) in the plan.
7. **Self-healing rule**: put the literal line *"If the plan file is missing, rebuild it from this summary before continuing."* at the top of the plan file and in the orchestrator's own state summary.
8. **Items table**: a table inside `Current state` with one row per program or item, `| Item | State | PR / issue | Needs owner |`. Item says what the work changes (an ID column may sit beside a `What` column), and each Needs owner cell is `no` or `yes: <decision>`. `plan-check` validates the cells, and `scripts/orch.py board` reads every plan's table into one board for the owner (`--json` for a dashboard).

Refresh durable state whenever a batch launches, a child switches models, completes, or lands, quota state changes, or a checkpoint is approved.

*Done when*: the plan file's `Current state` and the state summary carry all eight items, refreshed at the latest launch, switch, completion, landing, quota change, or checkpoint approval, and `plan-check` prints `action: ok`.

## Context refresh at batch boundaries

At a batch boundary, when this conversation's context exceeds about 300K tokens (the harness's context meter, or the latest call's input tokens), refresh durable state and restart from the plan file: on T3 Code, `t3_thread_send` to this thread with `freshContext: true`, `mode: queue`, and a message naming the plan file; elsewhere, a new conversation from the plan file (`references/orchestrator.md`). Above that size, every child message and notice costs more than rebuilding from the plan file.

*Done when*: past about 300K tokens at a batch boundary, the conversation has restarted from a plan file that `plan-check` passes.

## Completion notices

When a child reports completion (a harness task notification, or its final or `finished` milestone message), act on it in the same turn: read its result, take the next step it unblocks (the Step 5 quality gates in `references/verification.md`, a dependent batch item, or a report to the user). The turn ends with that next step started or done.

Before relaying a child's environment or "cannot" blocker to the user (a device reserved, a tool missing, no capacity, access denied), check it against the tool or evidence: run the tool's own status or list command, or read the error. When capacity exists or the tool is at fault, steer the child onto the working path instead of relaying the claim.

## Supervision loop

Scope the supervision loop strictly to children that do **not** send automatic completion wakeups to the orchestrator (top-level conversations, detached CLI runs, or harnesses without completion notices). Brief such children to message the orchestrator at each milestone where the harness lets them (`references/brief-template.md`), so the loop is a fallback for silence, not the main signal. Children that notify the orchestrator on completion rely on their completion wakeup alone (`references/harnesses.md`).

Schedule `scripts/orch.py tick <slug>.threads.json` as a command at `preferences.tick.interval_minutes` (default 30). Refresh the snapshot from the harness on each observation. If the harness has no command scheduler, run the tick on the next eligible user turn.

Snapshot format: an object with the canonical `repo`, ISO `updated_at`, optional `signals` (names), and `threads`. Each thread has `id`, `ref` (the ledger item), `role`, and `state`. Use `quota` plus `run_id` for a quota stop and `closed` for a finished item. When available, include ISO `progress_at`, integer `review_rounds`, and ISO `held_at` while a PR is held. Keep provider messages and secrets out of the snapshot.

- `action: none`: leave the run quiet. On `wake orchestrator`, send one message with the crossings and an idempotency key for the observation. Act on quota stops using `references/harnesses.md` or the orchestrator's own recovery in `references/orchestrator.md`. Use completion notices for stage transitions and completions.
- `action: stop supervision`: remove the schedule. The command stops on closure or the quiet limit. It tracks crossings in the sibling `<slug>.tick.json`.
- **Signals**: the plan and repo policy name checks from `preferences.tick.signals`. Configure each in user assets as a local command's argv. The command returns 0 when clear, 1 when tripped, or another exit code when the check failed.
- **Board**: run `scripts/orch.py board --publish <file>` to atomically publish JSON from Items tables and snapshots. Set `preferences.board.stale_hours` (default 8) for the active-data age marker, and `preferences.board.language` (default `en`) for the dashboard language tag.

*Done when*: each crossing wakes the orchestrator once, and closure or the quiet limit removes the schedule.

## Failure-mode retries

Run `python3 scripts/orch.py failure "<error text>" --ref <item>` (loads `Known failures:` from `--repo` automatically, or pass `--known 'REGEX=>ACTION'` to override) and follow its `action:` line, which already applies the ledger's retry count; log the outcome with `scripts/orch.py log --event complete` plus the `log:` flags it prints (`--ref` is a short item label, never a path). A stall has no error text: use its row.

Without Python, map how the child failed to the next action:

| How the child failed | Next action | Outcome |
|---|---|---|
| Quota error | The quota flow in `SKILL.md` Step 6 and `references/harnesses.md`. | `quota` |
| Context or turn cap hit | Start a replacement (confirm-stop below) with the partial results (branch, commit, last completed step) and a narrower scope covering only the remaining work. | `failed` |
| Tool or harness error | Retry once on the same model; if it recurs, rerun `select` with the failing model removed from `--available` and use its candidate. | `failed` |
| Transient infrastructure or CI failure | The single rerun in `references/verification.md`. | `ok` when the rerun passes, else `failed` |
| Stall | The harness row's stall handling in `references/harnesses.md`; for non-notifying children, the supervision loop above. | `stall` |
| Unknown | Retry once; a failed retry counts toward the two below. | `failed` |

After two failed retries of the same item, stop retrying it and report it to the user with the evidence (error text, last messages, ledger lines). Count per item across models, and only retries or replacements under the context-cap, tool or harness error, and unknown rows; quota switches, scheduled resumes, stall continuations, and infrastructure reruns do not count. `failure` counts these from the ledger by `--ref` and restarts at an `--outcome ok` completion without `--failure-class`, so give each item its own `--ref`.

*Done when*: each failed child's next action is taken from the `action:` line (or the table), its outcome is logged, and any item past two failed retries is reported to the user with evidence.

## Confirm stop before replacement

Before a replacement child writes to the same paths or branch as an old child, cancel the old child and confirm it stopped as the Cancel column in `references/harnesses.md` says. This covers every replacement, including the quota flow's new child (`references/harnesses.md` step 3); a quota-stopped child the harness resumes on its own counts as running until cancelled. Launch the replacement only after that confirmation: never run two writers on one checkout.

*Done when*: the Cancel column's confirming read shows the old child stopped before the replacement's first write.

## Idempotent child messages

When sending a launch, continuation, steer, or cancel request in a harness that supports idempotency keys (`references/harnesses.md`), derive the key deterministically from the target, action, and the child's last observed turn or message ID (for example `continue-<childId>-<lastTurnId>` or `launch-<batchRef>-<itemSlug>`) so retries for the same observed child state carry the identical key and deduplicate into a single turn.
