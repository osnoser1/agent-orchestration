# Batching, durable state, and supervision loop

Reach this file when coordinating multiple work items, acting on a child's completion or blocker, refreshing a large orchestrator context, supervising non-notifying children, deferring work after a user hold or a `defer`/`select` hold, retrying a failed child, or replacing one.

## Conflict-aware batching

Follow the backlog order unless an owner decision or deadline changes the sequence. Before launching items in parallel, compare each item's expected target paths, modules, schemas, lockfiles, and shared entrypoints:

1. **Detect overlap**: when repo policy (`references/repo-policy.md`) or repo scripts provide overlap tooling, run that tool; otherwise compare target paths and coupled modules directly.
2. **Partition into batches**:
   - **Independent items** (disjoint target areas) run in parallel in the current batch, by default at most two children per quota pool at once (a user or repo instruction may change the cap) so one batch does not drain a pool; place the rest on other pools or in the next batch. Treat a full pool as a batch cap rather than a quota wait: run `scripts/orch.py defer --ref <item> --pool-busy <pool>=<n> --pool-cap <cap>` with the selection arguments — it queues when `select`'s pool is at cap and no free pool gives an equally good pick — and follow its `action:` line.
   - **Overlapping items** (touching the same files or coupled module) run sequentially across ordered batches. Keep dependent items queued in durable state and launch each one only after the earlier item lands (or its branch becomes the dependent item's base).
   - **Instance cap**. Set `providers[].max_concurrent` in assets to apply one cap across the instance's quota groups. Share the ledger across coordinators. Use the same `--repo NAME`, `--ref`, and role on `select`, `defer`, or `exhaust` as on the selection receipt. The default repo is the checkout’s ledger identity. The cap applies to `select`, `defer`, and `exhaust`. Capacity for `launch` and `escalate` is caller-managed. Slots count for 24 hours or until completion. After confirming a child stopped, use its printed completion command, or run `defer --user-hold` for a user hold. Before any child retry or replacement, rerun `select` and log the new selection. Concurrent selections can race before their receipts are logged.

*Done when*: every item sits in a batch, overlapping items are ordered across batches, each batch's independent items stay within the pool cap, and items whose `select` pool is at cap with no equally good free pool are queued for the next batch via `defer --pool-busy`.

## Owner pause

Use `orch.py pause --plan <plan> --reason <reason>` when the owner asks to stop work until they explicitly release it. Scope the pause to the item or ref if the owner singled one out. Follow its cancellation action and verify the child and wakeup states through the harness and scheduler. At any wakeup, check the same plan and ref through `select` before continuing. Run `orch.py resume --plan <plan>` with the original scope only when the owner releases it.

*Done when*: the pause is recorded and the listed cancellations are confirmed, or the owner's release is recorded for the specified scope.

## Deferred launch

To record a hold or resume follow-up from `select`, pass `--ref <item>` or `--run-id <id>`. Use `--ref` to scope the entry to the item.

1. Run `orch.py defer` and follow its `action:` line. For an owner wait with a defined retry condition, pass `--user-hold`, `--ref`, and any known `--needs` and `--after` values.
2. When the harness supports delayed scheduling (`Scheduled resume` in `references/harnesses.md`), schedule a one-shot wakeup at `reset_or_renews + 2m` to launch the batch; otherwise report the renewal timestamp to the user. Remove it with `delete_scheduled_task` on T3 Code; elsewhere removal is unverified (see [Harness matrix](harnesses.md#harness-matrix)).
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
- Reports to: <coordinator-thread-id>
```

For a child orchestrator, set `Reports to` in its plan to route approval requests from `select`, `defer`, and `escalate` to that coordinator. Use one open plan per owner thread; automatic lookup requires a known current thread and exactly one matching open plan. An explicit `--plan` must belong to the current thread when it is known. Follow the action line's non-blocking default, record the choice in the plan, and hold only irreversible or outward-facing actions while awaiting the answer. The coordinator answers within its grants or asks the owner. For child-health attribution, set `Reports to`, or record its owner ID in the `Threads` column of an open item in the coordinator's Items table (a done row stops attributing it). Keep the child's PR and issue references in its Items table, including completed rows: references absent from the plan cannot be attributed. Set `Repo: owner/repo` for bare `#N` refs or use qualified refs. When child-health advice appears on the board or tick, read the child's thread and plan and send a concrete reprioritisation before the owner needs to ask. Configure `preferences.supervision.child_health` with `window_hours` (24), `cap_closures` (2), `repeat_friction` (2), and `escalations` (2), or set it to `off`.

**Pace and peers.** The coordinator owns each child's pace: check its rounds, caps, and repeated friction, and act before the owner has to ask. A peer coordinator is not a child. Launching it for one item does not make it a child, so close that row and keep `Reports to` out of its plan. Child health then stops reporting it, and you coordinate with it as an equal.

**Architecture before patches.** When child health reports repeated cap closures in one area, stop patching that path. Open or route to a redesign epic and put further fixes in its layers. Keep an old-path fix only for a security leak or a P1 landing blocker; make it minimal and add the regression case from the incident as a test.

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

Find the plan path, item ID, and owning thread on the `board` row. When updating another thread’s plan, pass `--source <receiving-thread>` to `orch.py item` and use any `decision route:` it prints. Record the answer in the same turn with `orch.py decide <plan> <id> "<decision>" --source <receiving-thread>` and follow its `action:` line. Send the generated message to the owning thread even if the plan write fails.

Before repeating a question, run `orch.py board --mine <thread>` or use `select --plan <plan> --ref <id>`. On `action: reuse decision`, run the printed command after confirming the answer covers the question. Reuse requires the same item ID and question text, and the answer must be at least as recent as a recorded question timestamp. An earlier-decision note leaves the question open. To dismiss current advice for that question, run `orch.py decide --reject <plan> <id>` and follow its `action:` line. Mirrored items are found by shared forge ref or an identical external ref. Set `Repo: owner/repo` for bare issue numbers. A state that explicitly waits for the owner moves to the configured blocked state until the owning thread applies the answer. Other states are preserved.

*Done when*: the answer is recorded on the item and the owning thread has it. If the plan is unwritable, the owning thread has the answer and the request to record it.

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

For a final implementer report, run [early handback triage](escalation.md#early-implementer-handback) before applying a completion notice. Bind the turn's run ID in its selection or dispatch receipt so its handback can be attributed unambiguously. Verify the result and any scope or review gates in [verification](verification.md). Apply verified notices and milestones in the same turn.

- **Terminal shortcut**. Run `orch.py item <plan> <id> --complete-event <run-id> --thread <worker> --state <state>`. Use the verified plan state and the run ID observed by both delivery routes. Record the run with `--worker-run` in the existing [dispatch acknowledgement](#dispatch-receipt) when the harness exposes it.
- **Structured notices**. Run `orch.py item lifecycle <plan> --event-file <json>` or pipe the notice to `--event-file -`. Include `item`, `worker`, `harness`, `run_id`, and `kind` (`terminal` or `milestone`). A terminal notice supplies `state`. A milestone supplies a stable `event_id` and observed `state`, `owner` (the Needs owner cell), `ref`, or `note`. To record a milestone during dispatch, confirm the `request_id` with the harness and include it.
- **Delivery**. Follow `action:` for reservations and reports. Replay after interruption. If a milestone conflicts with a newer edit, reconcile the listed fields and replay that event. A snapshot can still apply its other events.
- **Batch boundary**. Run `orch.py item sync <plan> --receipt` and follow `action:`. Use `--apply` to apply the observed forge states to the local plan.

*Done when*: verified events are recorded, listed actions are handled, and the batch boundary has a current `plan receipt:`.

Before relaying a child's environment or "cannot" blocker to the user (a device reserved, a tool missing, no capacity, access denied), check it against the tool or evidence: run the tool's own status or list command, or read the error. When capacity exists or the tool is at fault, steer the child onto the working path instead of relaying the claim.

## Supervision loop

Use supervision for orchestrator quota recovery and children without automatic wakeups (top-level conversations, detached CLI runs, or harnesses without completion notices). Ask children to report milestones as their harness allows ([milestone routing](brief-template.md#milestones-and-handback)).

**All plans**. Run `scripts/orch.py tick --plans-dir <dir> --snapshot <file>` and follow the `action:` lines. A routine can collect the [conversation snapshot](conversation-snapshot.md) and route each block.

**Single plan**. Schedule `scripts/orch.py tick <slug>.threads.json` for quota replay, signals, review crossings, or rebalancing. Follow its `action:` line and use `preferences.tick.interval_minutes` or the repo’s `Tick.interval_minutes` for cadence. Remove it with `delete_scheduled_task` on T3 Code; elsewhere removal is unverified (see [Harness matrix](harnesses.md#harness-matrix)).

**Managed fallback**. Run `orch.py tick --managed` with the single plan snapshot. Use the Items ID as `ref` and include the observed `harness` and `run_id`. After verifying the result through the available harness route, add the observed fields under `verified` (`state` for a closed worker, the milestone fields otherwise) and follow the printed `orch.py item lifecycle <plan> --snapshot <file>` action. Use the [terminal shortcut](#completion-notices) when the harness cannot bind the legacy worker's run at dispatch. During quota stops use the bound or unbound route allowed by the [harness matrix](harnesses.md) and reuse the existing quota recovery receipt. Keep the assignment when live resources prevent a switch and resume from that receipt via the allowed route.

**Progress**: set ISO `progress_at` on milestones and when a known wait clears. While awaiting a command, owner approval, or provider reset, set `wait_kind` to `command`, `approval`, or `provider-reset`. Omit it when the wait clears. Set `notifies: true` for harness-native completion delivery and `pending_work: false` for idle threads without work. Use `work_type` (lowercase slug, defaults to `role`) to select an inactivity bound.

**Rebalance**: at each observation and completion, run `scripts/orch.py rebalance <snapshot> --available <pairs>` with effective `current` (`provider:model@effort`) and `can_switch` in the snapshot. Follow `action:`. In `auto`, apply only `move` entries for idle threads and verify the instance afterward. `preferences.rebalance` defaults to `suggest`.
Rebalance ranks pools without task context or history and skips threads covered by an owner pause.

- `action: none`: leave the run quiet. On `wake orchestrator`, send one idempotent message with the crossings. Use the harness's completion or verification flow for stage transitions and completions, including `scripts/orch.py scope` with the saved inputs when required.
- `action: recover orchestrator quota`: use [quota recovery](orchestrator.md#quota-recovery-from-a-tick) in the tick itself. Retry pending recoveries from the plan on later ticks.
- `action: stop supervision`: remove the schedule with `delete_scheduled_task` on T3 Code; elsewhere removal is unverified (see [Harness matrix](harnesses.md#harness-matrix)).
- **Board**: run `scripts/orch.py board --publish <file>` for a local JSON dashboard. Delivery routines run `scripts/orch.py board --nudge` and follow its closing `action:` line. Use [on-demand supervision](conversation-snapshot.md#refresh-on-demand) for stalled conversations. Readiness uses recorded states and dependencies. See [Board policy](repo-policy.md#board-settings) for opt-in reconciliation and defaults.

*Done when*: each claimed all-plans block reaches its recipient. For a single plan, each crossing wakes or recovers its orchestrator once, and closure or the quiet limit removes its schedule.

### Board JSON

Run `orch.py board --json` across repositories. Add `--repo OWNER/REPO` for one repository and `--exceptions` for exception-only reads. Read `data.plans` on each page (16 KB by default). Repeat with the same filters and `--cursor <next_cursor>` until `next_cursor` is null or absent. On a stale-cursor error, restart the scan without `--cursor`.

## Failure-mode retries

Run `python3 scripts/orch.py failure "<error text>" --ref <item> --role <worker role> --repo <item checkout>` and follow its `action:` line. A provider refusal takes precedence over an overlapping known infrastructure signature. Run `orch.py log` with the printed `log:` flags to keep the completion tied to the same repo, item, and role. Use a short item label for `--ref`.

**Rate limit**. For per-minute token or request errors, pass `--provider` to use its optional `tpm_limit` when the error reports requested tokens. Follow the recovery steps in `action:`. For a fresh-context resume, carry the checkout, commit, completed steps, evidence, remaining scope, and verification still due.

**Provider refusal**. Pass `--provider`, `--model`, and the effective turn’s `--run-id` to `failure` and follow its `action:` line. Add `--select "<original select arguments>"` for a replacement decision and `--long-running` for a long-running thread. Use the new turn’s provider and run ID for a new refusal.

A reworded brief states the task's real, legitimate purpose plainly, such as a defensive review, an authorized deploy, or the owner's product decision. It describes the same work accurately and never hides or changes what the task does. A long-running thread resumes in a fresh child with a short brief instead of repeating in the blocked thread.

*Done when*: each failed child follows the action and its outcome is logged.

## Confirm stop before replacement

Before a replacement child writes to the same paths or branch as an old child, cancel the old child and confirm it stopped as the Cancel column in `references/harnesses.md` says. This covers every replacement, including the quota flow's new child (`references/harnesses.md` step 3); a quota-stopped child the harness resumes on its own counts as running until cancelled. Launch the replacement only after that confirmation: never run two writers on one checkout.

For a managed dispatch mismatch, remove the stopped child's assignment with `orch.py item PLAN ID --thread ID`, repeating `--thread` for each assignment to keep. Pass `--thread ""` to clear the last one. Reserve a new dispatch step for the replacement.

*Done when*: the confirming read shows the old child stopped before the replacement's first write, and a managed dispatch mismatch no longer lists that child's assignment.

## Idempotent child messages

When sending a launch, continuation, steer, or cancel request in a harness that supports idempotency keys (`references/harnesses.md`), derive the key deterministically from the target, action, and the child's last observed turn or message ID (for example `continue-<childId>-<lastTurnId>` or `launch-<batchRef>-<itemSlug>`) so retries for the same observed child state carry the identical key and deduplicate into a single turn.

## Worktree retirement

After a PR merges, check the [retirement setting](repo-policy.md#worktrees). If retirement is enabled and cleanup remains, run `scripts/orch.py worktrees --retire --branch <head>` from another checkout. Pass `--adapter github` to verify GitHub PR state.

*Done when*: the checkout is retired or the command gives a reason to keep it, or retirement is disabled.
