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

1. Run `orch.py defer` and follow its `action:` line. For an explicit owner hold, pass `--user-hold`, `--ref`, and any known `--needs` and `--after` values.
2. When the harness supports delayed scheduling (`Scheduled resume` in `references/harnesses.md`), schedule one wakeup at `reset_or_renews + 2m` to launch the batch; otherwise report the renewal timestamp to the user.
3. [Clear the follow-up](fallbacks.md#follow-up-kinds-and-due-rule) once the batch launches.

**Managed batch**. Give `select` or `defer` the managed `--plan <file>` and `--ref <item-id>`. Follow the selector's wakeup and apply the same selection and capacity gates to each listed independent item in this turn. Mark held Items blocked until the saved follow-up permits a retry. Use `item ready <plan>` to resume after an interruption.

**Short quota reset (`queue only this step`)**: use the printed retry time and the recorded `resume` entry for this step's `--ref`. Keep the other work running. At wakeup, probe again and rerun selection for the step with the same inputs. Without a scheduler, keep it queued for the next supervision tick or report the retry time. Clear the entry when the step starts.

*Done when*: the held item or queued step has a `resume` entry and a retry is scheduled, tracked by the tick, or reported. Clear the entry once the item or step starts.

## Durable orchestration state

Store multi-item batch and staged-run state in a user-local plan file (such as `~/.config/agent-orchestration/plans/<slug>.md`; keep it outside the target repository and public trackers), and keep a short state summary in the orchestrator's own context. This applies whether the children notify or not.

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
8. **Items**. Keep the [Items table](#items-table) and its adjacent dispatch receipts with the plan.
9. **Recovery fields**. Record `Verified head` (full commit SHA), `Phase`, `Remaining checks`, `Approvals`, `Blockers`, `Owner decisions`, `Artifacts`, and `Skills` as labeled fields in `Current state`. Use repo-relative artifact paths.

Refresh durable state whenever a batch launches, a child switches models, completes, or lands, quota state changes, or a checkpoint is approved. After each refresh, run `orch.py plan-check <plan>` and follow its `action:` line.

*Done when*: the plan file's `Current state` and the state summary carry the listed state, refreshed at the latest launch, switch, completion, landing, quota change, or checkpoint approval, and `plan-check` prints `action: ok`.

**Cold start**. Run `scripts/orch.py item handoff <plan>` and follow its `action:` line. For a managed batch, use the launch header's checked command, or pass `--multi-item` with the board's plan root. The brief stays local and redacts secret-like values.

### Items table

Create or edit rows with `orch.py item <plan> <id-or-title>` and follow its `action:` line. Use `--owner-thread <id>` when the harness cannot infer the owner. Capture worker changes through [lifecycle events](#completion-notices).

### Owner decisions

Find the plan and item on the `board` row or use the `decision route:` command from `item`. Run `orch.py decide <plan> <id> "<answer>" --source <receiving-thread>` and follow its `action:` line.

Before repeating a question, run `orch.py board --mine <thread>` or `select --plan <plan> --ref <id>`. Confirm that a suggested answer addresses the question before running the printed reuse command. To dismiss advice, run `orch.py decide --reject <plan> <id>` and follow its action. Use `Repo: owner/repo` to resolve bare forge refs.

**Delivery pending**. Use the receipt ID as the native idempotency key (T3 `clientRequestId`). Concurrent senders can receive the same request. Use transport deduplication, or coordinate one sender and look up the prior send before retrying. Run the printed `--ack` after verifying acceptance for the intended thread. Both `--ack` and `--source` equal to the recipient assert delivery and close it for that ID.

**Plan write pending**. The recipient gets the plan, item, and an instruction to record the exact answer if it is missing. Retry after write access returns. If the plan and its mirrors lack the answer, recover it from the source or recipient conversation and supply it to the retry. Use the printed `--reject` command to dismiss advice you cannot recover before asking again.

**Executable adapter**. Set `AGENT_ORCHESTRATION_DECISION_ADAPTER` for one-call delivery and acknowledgement, or override it with `decide --adapter EXECUTABLE`. The adapter reads one JSON object from stdin with `request_id`, `owner`, and `message`. Reuse the request ID on native retries. On verified acceptance, exit zero and return the same `request_id` and `owner` plus `"status": "delivered"`. Other results leave delivery pending. `AGENT_ORCHESTRATION_DECISION_ADAPTER_TIMEOUT` defaults to 10 seconds. After three unverified attempts, follow the action to verify manually or escalate.

**Receipt store**. The queue defaults to `decision-receipts.json` next to the active assets file. Use `AGENT_ORCHESTRATION_DECISION_RECEIPTS` to select another writable file. Delivered entries grow over time and preserve deduplication, so retain them while their decisions can be replayed. If the queue is unavailable, follow the printed repair action and verify any earlier send with the same request ID before routing again.

*Done when*: the receipt action confirms both delivery and the plan write, or reports what is pending and how to retry.

### Plan closure

When the board flags a finished plan (all items done and owner flags clear for `preferences.board.close_after_days`, default `2`), confirm completion and run `orch.py plan close <plan> --note "<reason>"`. Pass `--outcome dropped` if the unfinished work was dropped. The default `done` marks unfinished rows as completed. Read archived rows with `orch.py item <plan> <id> --json`. Run `orch.py plan reopen <plan>` to return the plan to the board with its closure notes and row states intact. Update states for any work that resumes. Keep briefs in `plans/briefs/` when organizing a batch.

*Done when*: each finished plan is closed or has a recorded reason to stay open.

### Skill updates

On an update notice, read the changed references named in the [changelog](changelog.md) and run the printed `orch.py board --ack-version` command.

Maintainers send notices to recipients listed by `tools/repo.py release` after publication.

*Done when*: the owner thread has acknowledged any requested update and notices go only to listed recipients.

### Dispatch receipt

Before sending a managed child launch, run `orch.py item <plan> <id> --dispatch <step>` and follow `action:`. Choose a stable step ID for this logical launch and pass the printed request ID to the harness. Record the child in the same turn with the same item and step plus `--thread <child-id> --thread-harness <harness>` and the returned `--worker-run <id>` when available. Include [the dispatch check](harnesses.md#verify-dispatch) in that call and follow its action. Pass `--state` for a custom in-progress state. Keep the adjacent `.dispatch.json` with the plan.

On a reconciliation action, recover the child by request ID or replay the same request on a harness that deduplicates it. On other harnesses, confirm no match before retrying. When the harness confirms no child was created and the step should be dropped, repeat the preparation command with `--abandon-dispatch`. Closing an item retires pending receipts and clears them from handoff. A late child ID can still be recorded for a closed item. Use a new step ID for authorized work after a receipt retires.

*Done when*: the receipt and plan record the child, state changes made while dispatch was in flight are preserved, and the verification action is applied.

## Context refresh at batch boundaries

At a batch boundary, refresh on whichever comes first:

- The harness reports that its own context reserve has been reached or warns that its context limit is near.
- The harness warns of compaction.
- Input tokens reach the effective threshold. Run `orch.py policy --context-tokens <count> --context-window <size>` and follow its `action:` line. Use `--context-model <catalog-id>` when the catalog supplies the window and `--repo` for another checkout.

**Migration from pre-0.60 assets.** If you copied `refresh_tokens: null` from the old example, use `refresh_tokens: auto` to adopt the provisional default or keep `null` to stay on harness signals.

Early ledger evidence found rework in 51 of 91 measured turns at 75–100% and 46 of 835 below 50%. Revisit after each measured bucket reaches 200 eligible turns ([calibration](https://github.com/osnoser1/agent-orchestration/issues/125)).

To refresh, checkpoint the plan and restart from it: on T3 Code, `t3_thread_send` to this thread with `freshContext: true`, `mode: queue`, and a message naming the plan file; elsewhere, follow the new-conversation route in `references/orchestrator.md`.

*Done when*: any refresh trigger at the boundary has led to a fresh context (or compacted turn) using a plan file that `plan-check` passes. Reload the durable plan after compaction.

### Refresh telemetry

When local usage capture is enabled, [link the turns around the refresh](usage.md#refresh-calibration).

## Completion notices

Verify the result and any scope or review gates in [verification](verification.md). Apply verified notices and milestones in the same turn.

- **Terminal shortcut**. Run `orch.py item <plan> <id> --complete-event <run-id> --thread <worker> --state <state>`. Use the verified plan state and the run ID observed by both delivery routes. Record the run with `--worker-run` in the existing [dispatch acknowledgement](#dispatch-receipt) when the harness exposes it.
- **Structured notices**. Run `orch.py item lifecycle <plan> --event-file <json>` or pipe the notice to `--event-file -`. Include `item`, `worker`, `harness`, `run_id`, and `kind` (`terminal` or `milestone`). A terminal notice supplies `state`. A milestone supplies a stable `event_id` and observed `state`, `owner` (the Needs owner cell), `ref`, or `note`. To record a milestone during dispatch, confirm the `request_id` with the harness and include it.
- **Delivery**. Follow `action:` for reservations and reports. Replay after interruption. If a milestone conflicts with a newer edit, reconcile the listed fields and replay that event. A snapshot can still apply its other events.
- **Batch boundary**. Run `orch.py item sync <plan> --receipt` and follow `action:`. Use `--apply` to apply the observed forge states to the local plan.

*Done when*: verified events are recorded, listed actions are handled, and the batch boundary has a current `plan receipt:`.

Before relaying a child's environment or "cannot" blocker to the user (a device reserved, a tool missing, no capacity, access denied), check it against the tool or evidence: run the tool's own status or list command, or read the error. When capacity exists or the tool is at fault, steer the child onto the working path instead of relaying the claim.

## Supervision loop

Use supervision for orchestrator quota recovery and children without automatic wakeups (top-level conversations, detached CLI runs, or harnesses without completion notices). Ask children to report milestones as their harness allows (`references/brief-template.md`).

**All plans**. Run `scripts/orch.py tick --plans-dir <dir> --snapshot <file>` and follow the `action:` lines. A routine can collect the [conversation snapshot](conversation-snapshot.md) and route each block.

**Single plan**. Schedule `scripts/orch.py tick <slug>.threads.json` for quota replay, signals, review crossings, or rebalancing. Follow its `action:` line and use `preferences.tick.interval_minutes` or the repo’s `Tick.interval_minutes` for cadence.

**Managed fallback**. Run `orch.py tick --managed` with the single plan snapshot. Use the Items ID as `ref` and include the observed `harness` and `run_id`. After verifying the result through the available harness route, add the observed fields under `verified` (`state` for a closed worker, the milestone fields otherwise) and follow the printed `orch.py item lifecycle <plan> --snapshot <file>` action. Use the [terminal shortcut](#completion-notices) when the harness cannot bind the legacy worker's run at dispatch. During quota stops use the bound or unbound route allowed by the [harness matrix](harnesses.md) and reuse the existing quota recovery receipt. Keep the assignment when live resources prevent a switch and resume from that receipt via the allowed route.

**Progress**: set ISO `progress_at` on milestones and when a known wait clears. While awaiting a command, owner approval, or provider reset, set `wait_kind` to `command`, `approval`, or `provider-reset`. Omit it when the wait clears. Set `notifies: true` for harness-native completion delivery and `pending_work: false` for idle threads without work. Use `work_type` (lowercase slug, defaults to `role`) to select an inactivity bound.

**Rebalance**: at each observation and completion, run `scripts/orch.py rebalance <snapshot> --available <pairs>` with effective `current` (`provider:model@effort`) and `can_switch` in the snapshot. Follow `action:`. In `auto`, apply only `move` entries for idle threads and verify the instance afterward. `preferences.rebalance` defaults to `suggest`.

- `action: none`: leave the run quiet. On `wake orchestrator`, send one idempotent message with the crossings. Use the harness's completion or verification flow for stage transitions and completions, including `scripts/orch.py scope` with the saved inputs when required.
- `action: recover orchestrator quota`: use [quota recovery](orchestrator.md#quota-recovery-from-a-tick) in the tick itself. Retry pending recoveries from the plan on later ticks.
- `action: stop supervision`: remove the schedule.
- **Board**: run `scripts/orch.py board --publish <file>` for a local JSON dashboard. Delivery routines run `scripts/orch.py board --nudge` and follow its closing `action:` line. Use [on-demand supervision](conversation-snapshot.md#refresh-on-demand) for stalled conversations. Readiness uses recorded states and dependencies. See [Board policy](repo-policy.md#board-settings) for opt-in reconciliation and defaults.

*Done when*: each claimed all-plans block reaches its recipient. For a single plan, each crossing wakes or recovers its orchestrator once, and closure or the quiet limit removes its schedule.

## Failure-mode retries

Run `python3 scripts/orch.py failure "<error text>" --ref <item>` and follow its `action:` line. A provider refusal takes precedence over an overlapping known infrastructure signature. Log the outcome with `orch.py log --event complete` and the printed `log:` flags. Use a short item label for `--ref`.

**Provider refusal**. Pass `--provider`, `--model`, `--role`, and the effective turn’s `--run-id` to `failure` and follow its `action:` line. Add `--select "<original select arguments>"` for a replacement decision and `--long-running` for a long-running thread. Use the new turn’s provider and run ID for a new refusal.

A reworded brief states the task's real, legitimate purpose plainly, such as a defensive review, an authorized deploy, or the owner's product decision. It describes the same work accurately and never hides or changes what the task does. A long-running thread resumes in a fresh child with a short brief instead of repeating in the blocked thread.

*Done when*: each failed child follows the action and its outcome is logged.

## Confirm stop before replacement

Before a replacement child writes to the same paths or branch as an old child, cancel the old child and confirm it stopped as the Cancel column in `references/harnesses.md` says. This covers every replacement, including the quota flow's new child (`references/harnesses.md` step 3); a quota-stopped child the harness resumes on its own counts as running until cancelled. Launch the replacement only after that confirmation: never run two writers on one checkout.

For a managed dispatch mismatch, remove the stopped child's assignment with `orch.py item PLAN ID --thread ID`, repeating `--thread` for each assignment to keep. Pass `--thread ""` to clear the last one. Reserve a new dispatch step for the replacement.

*Done when*: the confirming read shows the old child stopped before the replacement's first write, and a managed dispatch mismatch no longer lists that child's assignment.

## Idempotent child messages

When sending a launch, continuation, steer, or cancel request in a harness that supports idempotency keys (`references/harnesses.md`), derive the key deterministically from the target, action, and the child's last observed turn or message ID (for example `continue-<childId>-<lastTurnId>` or `launch-<batchRef>-<itemSlug>`) so retries for the same observed child state carry the identical key and deduplicate into a single turn.
