# Orchestrator: ladder, own quota, and launch

Use this file to route implementation, handle production changes, and manage orchestrator selection, quota recovery, or top-level launches. Coordination rubric and ladder adapted from [claude-code-multi-agent-orchestrator](https://github.com/mdharastani-pixel/claude-code-multi-agent-orchestrator). Launch spec and pool caps inspired by [shinpr/sub-agents-skills](https://github.com/shinpr/sub-agents-skills) and Kraft.

## Route implementation

Before editing as an orchestrator, run `scripts/orch.py scope --repo-dir DIR --base REF --role orchestrator --task implementation --risk LEVEL --outcome TEXT --stop TEXT` and follow its `action:` line. When delegation applies (`preferences.surface.delegate_high_risk` or repo `Surface`), send the generated brief with the worker's checkout and verification commands. For a scope probe or small confirmation test, use ordinary `scope` or `--task confirmation`.

*Done when*: the worker owns the implementation and has its outcome and stop criterion, or the coordinator has the scope or confirmation result.

## Production changes

For targets in repo policy `Prod`, run `scripts/orch.py prod-check --target <path-or-host>` and follow its `action:` line. Pass `--landed` after the carrying PR lands; it checks `HEAD` (or `--revision <full-commit-sha>`) against one fetched remote default branch without fetching. Selection uses `--remote NAME`, then repo policy `Prod-remote`, then `preferences.prod_remote`, then `origin`; output names the source. In a fork checkout (`origin` is the fork), set `Prod-remote: upstream` for that repository or pass `--remote upstream`. Fetch and set the target remote default before checking; for squash merges or merge queues, pass the commit that landed. Pass `--plan-exception` for an explicit exception recorded in the plan. Pass `--active-incident <id>` only when the plan names an active incident covering this change.

Brief the worker with scope, rollback, and evidence. `Prod-changes` can permit direct work within the named incident (`preferences.prod_changes` defaults to `delegate`). Pass the plan's `--observation-until` with an explicit UTC offset. Supply `--window-approved` or `--change-approved` when the owner grants the corresponding approval. `preferences.prod_window_override` defaults to `ask`.

*Done when*: the change follows the command's action and the plan history records authorization, outcome, and rollback evidence.

## Orchestrator ladder (`select --role orchestrator`)

Choose a coordinating conversation's model with `scripts/orch.py select --role orchestrator --coordination <0|1|2> --available <provider:model,...>` and follow its `action:` line; log it with `log --role orchestrator --rubric <rubric>`.

**Per-phase effort**: keep `preferences.orchestrator.phase_effort` off until the ledger holds about 10 runs per model@effort. When enabled, run `orch.py select --role orchestrator --phase plan|review|supervise --current <base-rung>` at the phase boundary and follow its `action:` line. Use the base rung for escalation.

## Orchestrator's own quota

Keep coordinating on a usable model when the orchestrating conversation's own pool reaches `low` or is exhausted, selecting replacements through the **Orchestrator ladder**:

Use `orchestrator-self-<thread-id>` as the ref below, substituting this conversation’s harness thread ID. If unavailable, choose a stable conversation ID and reuse it through recovery.

1. **Low threshold (before a forced stop)**: run `scripts/orch.py select --role orchestrator --coordination <0|1|2> --ref orchestrator-self-<thread-id>` (this conversation's `coordination` score from the `references/selection.md` rubric) with the orchestrator's `low` pool omitted from `--available`. Switch now only on a `launch the orchestrator on …` action; on `hold until`, `ask`, `no usable model`, or `no tier match`, keep coordinating on the `low` pool and clear the entry with `scripts/orch.py followups --done orchestrator-self-<thread-id>`.
2. **Exhausted (if this conversation can still run commands)**: run `scripts/orch.py exhaust <provider> "<error>" --self --coordination <0|1|2> --available <provider:model,...> --ref orchestrator-self-<thread-id>` (add `--model` or `--group` per `references/quota-errors.md`) and follow its `action:` line; clear `orchestrator-self-<thread-id>` with `scripts/orch.py followups --done orchestrator-self-<thread-id>` after a resume completes. If the harness halted the turn, use [quota recovery from a tick](#quota-recovery-from-a-tick) or resume from durable state and follow the saved decision.
3. **Switch in place or hand off**: when `select`, `exhaust --self`, or `escalate --role orchestrator` names a target:
   - **Harness can switch this conversation**: apply its **Switch model in place** cell (`references/harnesses.md`). On T3 Code, branch on the provider instance:
     - **Same instance** (model or effort only): call `t3_thread_configure` omitting `threadId` with the target `modelSelection`, then call it with no arguments to read this thread's effective `modelSelection` (**verified**).
     - **Another instance**: the call fails while this thread has an active turn (**observed**), so switch from outside the turn. Record the target, this thread's ID, and its current `runId` in durable state. When the user explicitly asks, schedule one unbound one-shot `schedule_task` (`bindToCurrentThread: false`, `runAt` about 1 min ahead, `clientRequestId` `switch-<runId>-<attempt>`, attempt 1), and end the turn; otherwise report the required switch. Remove the task with `delete_scheduled_task`. That run reads the thread (`t3_thread_read` `limit: 1`). While a turn is running or queued, reschedule 1 min later with the next attempt, at most 3, then queue one message telling the thread the switch did not apply. Once idle, configure the target and verify it as below. When the check permits continuation and the thread is still idle, send one continue message (`clientRequestId` `continue-<runId>`). *Unverified* end to end.

     Use the settings response for the [dispatch check](harnesses.md#verify-dispatch) with `--resumed` and follow its action before continuing. [Log the switch selection](improvement.md#decision-ledger-scriptsorchpy-log) as `orchestrator` on the `conversation` surface.
   - **Harness cannot switch its own model**: give the user the command from the harness's **Switch model in place** cell when that command can select the target model (e.g. Claude Code `/model` within Anthropic models); otherwise hand off durable state to a new conversation launched from a `role: orchestrator` spec with `scripts/orch.py launch <spec>` (**Launch and header contract**; follow `SKILL.md` Step 7 for `preferences.new_conversations`).
4. **Nothing usable (`hold until <time>`)**: pause the supervision tick as the `action:` line says, schedule this conversation's resume at `earliest_reset + 2m` per the **Scheduled resume** column (`references/harnesses.md`; or report the reset time when no scheduler exists) and refresh durable state (`references/supervision.md`).
5. **Replay input after quota recovery**: in the first usable turn after a switch, scheduled resume, or automatic renewal, run the managed handoff command from the launch header when present. Inspect the runs that failed on quota during the stop. Use the harness matrix's failed-run history (`references/harnesses.md`) to recover incoming scheduled or user messages. For each stable delivery ID, skip entries already resolved in the plan and check any effects before retrying. Process the remaining inputs in order, recording `replayed`, `already handled`, or `obsolete` with the reason. If the harness cannot recover an input, report the evidence gap and keep that run pending in the plan.

*Done when*: this conversation keeps coordinating with `orchestrator-self-<thread-id>` cleared or has one resume scheduled or reported. A switched model is verified and logged or receives durable state in a handoff. After recovery, the plan accounts for the input of every quota-failed run during the stop.

### Quota recovery from a tick

On `action: recover orchestrator quota`, read the stopped run and confirm the thread is idle. For its `runId`, skip `processed` and replay a `pending` decision with the same idempotency keys. For a new stop, use the stopped thread’s ID in the ref and run `scripts/orch.py exhaust <provider> "<error>" --self --coordination <c> --available <pairs> --ref orchestrator-self-<thread-id> --schedule <id>`. Save its action as `pending` before applying it.

- **Switch**: apply step 3 to the idle thread. Confirm the effective model or handoff, then send one resume with key `continue-<runId>` and the input replay step.
- **Hold**: confirm a one-shot resume at the printed time with key `resume-<runId>`, then pause the recurring tick. The one-shot queues a continuation with input replay if idle and re-enables the tick after the queue or an active turn is confirmed.

*Done when*: the plan marks the run `processed` after the switch or scheduled resume is confirmed. The next usable turn replays inputs as in step 5.

## Spec keys (`<name>.launch.yaml`)

Use a `<name>.launch.yaml` spec (`assets/orchestrator.launch.example.yaml`) whenever you open a new top-level conversation for an **orchestrator**, or for an **implementer** or **reviewer** that runs as its own top-level conversation (`surface: conversation` in `references/harnesses.md`). Store real specs and briefs in `~/.config/agent-orchestration/plans/` (outside git).

Use the [example spec](../assets/orchestrator.launch.example.yaml) as a starting point. Supply current `provider:model` discovery in the spec’s `available` list or via `orch.py launch --available <pairs>`. A nonempty list is required. Pass the implementing model in `implementer` for a reviewer.

## Launch and header contract

1. **Resolve**: run `scripts/orch.py launch <spec>` and follow its `action:` line.
2. **Dispatch**: use the [compiled brief or harness payload](brief-template.md#compile-and-dispatch). [Verify dispatch](harnesses.md#verify-dispatch) with the selection receipt. For a hand-written launch, use the tuple and tier from `requested:` and ref from `log:`.
3. **Phase-boundary header**: at each phase boundary, the launched orchestrator repeats the launch header updated with the active rung and remaining escalations and budget.
4. **Phase receipts**: bind the compiled selection receipt, or run the printed selection log for a hand-written launch. Use the header's closure command with `--outcome` at phase end. Add `--handback` for a handback. Use the same phase ref for the supervisor in snapshots. Inspect the result with `history --role orchestrator` and `ledger-check`.

*Done when*: the launch decision and dispatch check are applied, and a started conversation has a selection receipt.

## Codex CLI dispatch and scheduling

Run `scripts/orch.py launch <spec> --harness codex` for a CLI conversation. Follow its `action:` line and use the generated `command` field from the payload. Use the active CLI provider in discovery. Match the account used for quota probing. For a named provider instance, configure its existing `probe.codex_home` or pass `--codex-profile`, then verify the account before dispatch.

Record `thread.started.thread_id` from JSON output with the [dispatch receipt](supervision.md#dispatch-receipt). For a fresh child, use `item handoff` and dispatch through current harness discovery.

For a stopped Codex session, use the original working directory and add `--resume <uuid>` to the launch command. For a quota wakeup or periodic supervision, use [Codex CLI scheduling](codex-scheduling.md).
