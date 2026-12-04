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

**Managed batch**. Give `select` or `defer` the managed `--plan <file>` and `--ref <item-id>`. Follow the selector's wakeup and apply the same selection and capacity gates to each listed independent item in this turn. Mark held Items blocked until the saved follow-up permits a retry. Use `item ready <plan>` to resume after an interruption.

**Short quota reset (`queue only this step`)**: use the printed retry time and the recorded `resume` entry for this step's `--ref`. Keep the other work running. At wakeup, probe again and rerun selection for the step with the same inputs. Without a scheduler, keep it queued for the next supervision tick or report the retry time. Clear the entry when the step starts.

*Done when*: the held item or queued step has a `resume` entry and a retry is scheduled, tracked by the tick, or reported. Clear the entry once the item or step starts.

## Durable orchestration state

Store multi-item batch and staged-run state in a user-local plan file (such as `~/.config/agent-orchestration/plans/<slug>.md`; keep it outside the target repository and public trackers), and keep a short state summary in the orchestrator's own context. This applies whether the children notify or not.

Keep the plan file a snapshot, not a log: a `## Current state` section rewritten in place (about 150 lines), with dated history appended to `<slug>.log.md` next to it. After each refresh, run `scripts/orch.py plan-check <plan file>` and follow its `action:` line.

Put the owning conversation ID in the first field of `Current state`:

```markdown
## Current state
- Owner thread: <owning-thread-id>
```

Carry everything required to resume cold after context compaction or a new session:

1. **Provider quota snapshot**: current status, `used_percent`, and `resets_at` from `scripts/orch.py probe`.
2. **Batch-relevant preferences**: active `assets.yaml` settings (`ui_fallback`, `below_tier`, `new_conversations`, `design_checkpoints`, `evidence`), repo policy lines (`references/repo-policy.md`), and user instructions for the batch.
3. **Open children**: each active child's ID/link, role, `provider / model @ effort`, target paths, worktree, branch, `scope` inputs (base ref, size budget, `--expect` globs), status, and Phase 2 model and check time when staged (`references/fallbacks.md`).
4. **Approved checkpoints**: concrete design or scope decisions the user already approved (`references/verification.md`), so resumed sessions reuse the recorded approval directly.
5. **Remaining batches**: ordered pending batches with their conflict dependencies and briefs, or the user-local plan file path holding them.
6. **Supervision handles**: `OWNER_LANGUAGE`, orchestrator thread ID, schedule ID, `coordination` score, `--available` pairs or capabilities file, and the run decisions and replay outcomes in [quota recovery](orchestrator.md#quota-recovery-from-a-tick).
7. **Self-healing rule**: put the literal line *"If the plan file is missing, rebuild it from this summary before continuing."* at the top of the plan file and in the orchestrator's own state summary.
8. **Items**. Follow the [plan update rule](../SKILL.md#7-decide-ask-report) and its command's `action:` line. See the [table format](#items-table).
9. **Recovery fields**. Record `Verified head` (full commit SHA), `Phase`, `Remaining checks`, `Approvals`, `Blockers`, `Owner decisions`, `Artifacts`, and `Skills` as labeled fields in `Current state`. Use repo-relative artifact paths.

Refresh durable state whenever a batch launches, a child switches models, completes, or lands, quota state changes, or a checkpoint is approved.

*Done when*: the plan file's `Current state` and the state summary carry the listed state, refreshed at the latest launch, switch, completion, landing, quota change, or checkpoint approval, and `plan-check` prints `action: ok`.

**Cold start**. Run `scripts/orch.py item handoff <plan>` and follow its `action:` line. For a managed batch, use the launch header's checked command, or pass `--multi-item` with the board's plan root. The brief stays local and redacts secret-like values.

### Items table

Create and update rows with `orch.py item` using a title or existing ID. Pass `--new` for a new single-token title and follow the write's `action:` line. Pass `--owner-thread <id>` to fill the routing instruction when another conversation owns the plan or the harness cannot identify the owner. Without Python, maintain `| Item | State | PR / issue | Needs owner |` in `Current state`, with `no` or `yes: <decision>` in `Needs owner`. Optional columns are `ID`, `After`, `Note`, and `Updated`. Put the work's own forge refs in `PR / issue` and prerequisite IDs in `After`. Repeat `--thread <id>` to replace the assignment list. Pass `--thread-harness <harness>` to tag those IDs for coverage checks. Omit the flags to preserve assignments or pass `--thread ''` to clear them. Use `--replace-thread=<old-id> --thread=<new-id> --thread-harness=<harness>` to replace one assignment and preserve its peers.

### Owner decisions

Find the plan path, item ID, and owning thread on the `board` row. When updating another thread’s plan, pass `--source <receiving-thread>` to `orch.py item` and use any `decision route:` it prints. Record the answer in the same turn with `orch.py decide <plan> <id> "<decision>" --source <receiving-thread>` and follow its `action:` line. Send the generated message to the owning thread even if the plan write fails. Without Python, clear `Needs owner`, append the timestamped answer and its source to the item note when writable, and notify the owning thread.

Before repeating a question, run `orch.py board --mine <thread>` or use `select --plan <plan> --ref <id>`. On `action: reuse decision`, run the printed command after confirming the answer covers the question. Reuse requires the same item ID and question text, and the answer must be at least as recent as a recorded question timestamp. An earlier-decision note leaves the question open. To dismiss current advice for that question, run `orch.py decide --reject <plan> <id>` and follow its `action:` line. Mirrored items are found by shared forge ref or an identical external ref. Set `Repo: owner/repo` for bare issue numbers. Without Python, read the matching plan rows and check their recorded answers before contacting the owner. A state that explicitly waits for the owner moves to the configured blocked state until the owning thread applies the answer. Other states are preserved.

*Done when*: the answer is recorded on the item and the owning thread has it. If the plan is unwritable, the owning thread has the answer and the request to record it.

### Plan closure

When the board flags a finished plan (all items done and owner flags clear for `preferences.board.close_after_days`, default `2`), confirm completion and run `orch.py plan close <plan> --note "<reason>"`. Pass `--outcome dropped` if the unfinished work was dropped. The default `done` marks unfinished rows as completed. Read archived rows with `orch.py item <plan> <id> --json`. Run `orch.py plan reopen <plan>` to return the plan to the board with its closure notes and row states intact. Update states for any work that resumes. Keep briefs in `plans/briefs/` when organizing a batch.

*Done when*: each finished plan is closed or has a recorded reason to stay open.

### Skill updates

At the first `orch.py board --mine <thread>` phase check, a thread with an existing plan starts from the previous release listed in the changelog. A thread without a plan starts from the installed version. On an update notice, read `SKILL.md` and the references listed in the [changelog](changelog.md), then run the printed `board --ack-version` command. Board records the version automatically when every intervening release says there are no orchestrator-facing changes.

Maintainers send notices to recipients listed by `tools/repo.py release` after publication. `preferences.release.notify` defaults to `active-only` (owners of plans with in-progress items). Set `all` for every known plan owner or `none` to rely on phase checks.

*Done when*: the owner thread has acknowledged any requested update and notices go only to listed recipients.

### Dispatch receipt

Before sending a managed child launch, run `orch.py item <plan> <id> --dispatch <step>` and follow `action:`. Choose a stable step ID for this logical launch. Pass the printed request ID to the harness and record its returned child in the same turn with the same item and step plus `--thread <child-id> --thread-harness <harness>`. Pass `--state` for a custom in-progress state. Keep the adjacent `.dispatch.json` with the plan.

On a reconciliation action, recover the child by request ID or replay the same request on a harness that deduplicates it. On other harnesses, confirm no match before retrying. When the harness confirms no child was created and the step should be dropped, repeat the preparation command with `--abandon-dispatch`. Closing an item retires pending receipts and clears them from handoff. A late child ID can still be recorded for a closed item. Use a new step ID for authorized work after a receipt retires.

*Done when*: the receipt records the child, and the plan lists its assignment without reverting state changes made while dispatch was in flight.

## Context refresh at batch boundaries

At a batch boundary, refresh on whichever comes first:

- The harness reports that its own context reserve has been reached or warns that its context limit is near.
- The harness warns of compaction.
- Input tokens reach the effective threshold. Run `orch.py policy --context-tokens <count> --context-window <size>` and follow its `action:` line. Use `--context-model <catalog-id>` when the catalog supplies the window and `--repo` for another checkout.

The provisional default is `preferences.context.refresh_percent: 75`. Set `preferences.context.refresh_tokens` to an absolute count or leave it at `auto` to use the percentage. An explicit `null` for the effective key disables the token trigger. See [repo overrides and precedence](repo-policy.md#typed-fields). Without Python, compare the observed count with the effective threshold when it can be calculated. Use harness signals when the threshold is disabled or the window is unknown.

**Migration from pre-0.60 assets.** If you copied `refresh_tokens: null` from the old example, use `refresh_tokens: auto` to adopt the provisional default or keep `null` to stay on harness signals.

Early ledger evidence found rework in 51 of 91 measured turns at 75–100% and 46 of 835 below 50%. Revisit after each measured bucket reaches 200 eligible turns ([calibration](https://github.com/osnoser1/agent-orchestration/issues/125)).

To refresh, checkpoint the plan and restart from it: on T3 Code, `t3_thread_send` to this thread with `freshContext: true`, `mode: queue`, and a message naming the plan file; elsewhere, follow the new-conversation route in `references/orchestrator.md`.

*Done when*: any refresh trigger at the boundary has led to a fresh context (or compacted turn) using a plan file that `plan-check` passes. Reload the durable plan after compaction.

### Refresh telemetry

When local usage capture is enabled, [link the turns around the refresh](usage.md#refresh-calibration).

## Completion notices

When a child reports completion (a harness task notification, or its final or `finished` milestone message), act on it in the same turn: read its result, take the next step it unblocks (the Step 5 quality gates in `references/verification.md`, a dependent batch item, or a report to the user). The turn ends with that next step started or done.

**Managed completion**. Verify the result and run `orch.py item <plan> <id> --complete-event <run-id> --thread <child-id> --state <state>`. Use the same observed child run ID for native notices and snapshot recovery. Pass its printed event ID to `report --event` for the owner update. Replayed notices resume the item action even if the owner report already ran. Reserve every ensuing launch with its stable step ID using [dispatch receipts](#dispatch-receipt).

**Progress relays**. Record an ordinary child message with `orch.py item <plan> <id> --from <child-id>` and any changed fields. Pass `--failure-class <class>` for a classified failure, or `--failure-class none` when it clears. Follow `action: report` or `action: silent`. Under `preferences.supervision.report_progress: on-state-change` (default), report on a changed item state, owner decision, or failure class. State comparison ignores capitalization, extra whitespace, and a colon-delimited progress suffix that leaves the state category unchanged. Set `always` to relay every update. On `silent`, record any progress in the item note and finish the turn quietly. Include relevant progress with the next state change. Without Python, compare those fields with the plan before relaying.

*Done when*: the item records the verified state, each unblocked item's next step is accounted for, and the owner receives only the relays called for by the active setting.

Before relaying a child's environment or "cannot" blocker to the user (a device reserved, a tool missing, no capacity, access denied), check it against the tool or evidence: run the tool's own status or list command, or read the error. When capacity exists or the tool is at fault, steer the child onto the working path instead of relaying the claim.

## Supervision loop

Use supervision for orchestrator quota recovery and children without automatic wakeups (top-level conversations, detached CLI runs, or harnesses without completion notices). Ask children to report milestones as their harness allows (`references/brief-template.md`).

**All plans**. Run `scripts/orch.py tick --plans-dir <dir> --snapshot <file>` and follow the `action:` lines. A routine can collect the [conversation snapshot](conversation-snapshot.md) and route each block.

**Single plan**. For quota replay, signals, review crossings, or rebalancing, schedule `scripts/orch.py tick <slug>.threads.json` at `preferences.tick.interval_minutes` (default 30) with a fresh snapshot. Without a scheduler, run it on the next eligible user turn.

**Managed fallback**. Pass `--managed` with the single plan's snapshot. Include the verified `run_id` of each closed child and set its `ref` to the Items ID. Route completion crossings to the managed handler. A completion remains actionable until the handler records it. Ready items wake the orchestrator when their set, worker membership, or a worker state changes. Stalls and other threshold crossings share that tick. During normal supervision, an unreconciled dispatch on an open item repeats its action every tick until it is reconciled or abandoned. Use a scheduler or next eligible turn allowed by the [harness matrix](harnesses.md), including an unbound route when a bound run cannot execute during a quota stop. Use the existing quota recovery receipt for one retry per stopped run. If a harness rejects a switch with live resources, keep the assignment and use the allowed idle-thread or scheduled resume route from the same receipt.

Snapshot keys are canonical `repo`, ISO `updated_at`, optional `signals` (names), and `threads`. Set optional `owner_thread` to the owning thread ID when multiple orchestrators share the plan. Each thread has `id`, `ref` (ledger item), `role` (`implementer`, `reviewer`, `orchestrator`), and `state`. Open states are `queued`, `running`, `waiting`, `idle`, `held`, and `quota`. Use `closed` for finished items (`complete`, `completed`, `done`, `landed`, `merged`, `cancelled`, `canceled`, and `aborted` also close them). Include `run_id` when known and integer `review_rounds` or ISO `held_at` when available. Keep errors and secrets out of the snapshot.

**Progress**: set ISO `progress_at` on milestones and when a known wait clears. While awaiting a command, owner approval, or provider reset, set `wait_kind` to `command`, `approval`, or `provider-reset`. Omit it when the wait clears. Set `notifies: true` for harness-native completion delivery and `pending_work: false` for idle threads without work. Use `work_type` (lowercase slug, defaults to `role`) to select an inactivity bound.

**Rebalance**: at each observation and completion, run `scripts/orch.py rebalance <snapshot> --available <pairs>` with effective `current` (`provider:model@effort`) and `can_switch` in the snapshot. Follow `action:`. In `auto`, apply only `move` entries for idle threads and verify the instance afterward. `preferences.rebalance` defaults to `suggest`.

- `action: none`: leave the run quiet. On `wake orchestrator`, send one idempotent message with the crossings. Use the harness's completion or verification flow for stage transitions and completions, including `scripts/orch.py scope` with the saved inputs when required.
- `action: recover orchestrator quota`: use [quota recovery](orchestrator.md#quota-recovery-from-a-tick) in the tick itself. Retry pending recoveries from the plan on later ticks.
- `action: stop supervision`: remove the schedule. The command stops on closure or the quiet limit. It tracks crossings in the sibling `<slug>.tick.json`.
- **Stall advisory**: `tick` reports one crossing per overdue run and progress milestone for `running`, `waiting`, or `idle` work eligible for polling with no `wait_kind`. When a known wait clears, age starts at the first runnable observation. Set `preferences.tick.stall_minutes_by_work_type` (default `{}`) for positive minute bounds, or `preferences.tick.stall_minutes` (default 60) for the fallback. `Tick` overrides individual entries. Confirm activity and follow [confirm stop before replacement](#confirm-stop-before-replacement) before replacing a child.
- **Timing**: `preferences.tick` defaults are `jitter_seconds: 5` (early tolerance for quiet credit, at most half the interval), `max_quiet_ticks: 12`, `pr_hold_hours: 24`, and `signal_timeout_seconds: 5` (repo may lower it). `preferences.review.max_rounds` defaults to `3`. New crossings are evaluated at every tick.
- **Signals**: `preferences.tick.signals` defaults to `{}`. Define each local check as a string argv list with numeric arguments quoted. The snapshot and `Tick.signals` name checks by key. Exit `0` means clear, `1` tripped, other codes failed.
- **Board**: run `scripts/orch.py board --publish <file>` for a local JSON dashboard. Delivery routines run `scripts/orch.py board --nudge` and follow its closing `action:` line. Use [on-demand supervision](conversation-snapshot.md#refresh-on-demand) for stalled conversations. Readiness uses recorded states and dependencies. See [Board policy](repo-policy.md#board-settings) for opt-in reconciliation and defaults.

*Done when*: each claimed all-plans block reaches its recipient. For a single plan, each crossing wakes or recovers its orchestrator once, and closure or the quiet limit removes its schedule.

## Failure-mode retries

Run `python3 scripts/orch.py failure "<error text>" --ref <item>` (loads `Known failures:` from `--repo` automatically, or pass `--known 'REGEX=>ACTION'` to override) and follow its `action:` line, which already applies the ledger's retry count; log the outcome with `scripts/orch.py log --event complete` plus the `log:` flags it prints (`--ref` is a short item label, never a path). A stall has no error text: use its row.

**Provider refusal**. Pass `--provider`, `--model`, `--role`, and the effective turn's `--run-id` to `failure` and follow its `action:` line. Add `--select "<original select arguments>"` so a switch prints a runnable `select` that excludes the refused instances, and `--long-running` for a long-running thread such as a deploy. The catalog matches whole structured values with `refusal_patterns` and case-insensitive messages with `refusal_text_patterns`. Extend them through `preferences.refusal.patterns` and `preferences.refusal.text_patterns` (both default to `{}`), keyed by provider instance, backend, family or `*`. Each refusal is logged as `refusal` friction with its provider, model, family, excerpt, and next step. The family limit counts the families recorded on those rows; rows without a family never count as one. Use the new turn's provider and run ID if the next attempt also refuses; repeating a recorded run ID with the same provider replays its decision, and with another provider it fails and asks for a new run ID; neither writes.

A reworded brief states the task's real, legitimate purpose plainly, such as a defensive review, an authorized deploy, or the owner's product decision. It describes the same work accurately and never hides or changes what the task does. A long-running thread resumes in a fresh child with a short brief instead of repeating in the blocked thread.

Without Python, map how the child failed to the next action:

| How the child failed | Next action | Outcome |
|---|---|---|
| Quota error | The quota flow in `SKILL.md` Step 6 and `references/harnesses.md`. | `quota` |
| Provider refusal | Retry the same instance up to `preferences.refusal.retries` times (default `1`), with the brief reworded when `preferences.refusal.reword_first` is true (default), otherwise unchanged. Then exclude that instance and dispatch the next `select --role <role>` candidate with the same accurate brief. Stop and report to the owner once refusals for the item and role span `preferences.refusal.max_families` families (default `2`; the first family still uses its retries). Repo `Refusal` overrides all three. | `failed` (`refusal`) |
| Early implementer handback | Record the run and follow [escalate](escalation.md). | `incomplete` |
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
