# Orchestrator: ladder, own quota, and launch

Use this file to route implementation, handle production changes, and manage orchestrator selection, quota recovery, or top-level launches. Coordination rubric and ladder adapted from [claude-code-multi-agent-orchestrator](https://github.com/mdharastani-pixel/claude-code-multi-agent-orchestrator). Launch spec and pool caps inspired by [shinpr/sub-agents-skills](https://github.com/shinpr/sub-agents-skills) and Kraft.

## Route implementation

Before editing as an orchestrator, run `scripts/orch.py scope --repo DIR --base REF --role orchestrator --task implementation --risk LEVEL --outcome TEXT --stop TEXT` and follow its `action:` line. When delegation applies (`preferences.surface.delegate_high_risk` or repo `Surface`), send the generated brief with the worker's checkout and verification commands. For a scope probe or small confirmation test, use ordinary `scope` or `--task confirmation`.

*Done when*: the worker owns the implementation and has its outcome and stop criterion, or the coordinator has the scope or confirmation result.

## Production changes

For targets in repo policy `Prod`, run `scripts/orch.py prod-check --target <path-or-host>` and follow its `action:` line. Pass `--landed` after the carrying PR lands or `--plan-exception` for an explicit exception recorded in the plan. Pass `--active-incident <id>` only when the plan names an active incident covering this change.

Brief the worker with scope, rollback, and evidence. `Prod-changes` can permit direct work within the named incident (`preferences.prod_changes` defaults to `delegate`). Pass the plan's `--observation-until` with an explicit UTC offset. Supply `--window-approved` or `--change-approved` when the owner grants the corresponding approval. `preferences.prod_window_override` defaults to `ask`.

*Done when*: the change follows the command's action and the plan history records authorization, outcome, and rollback evidence.

## Orchestrator ladder (`select --role orchestrator`)

Choose a coordinating conversation's model with `scripts/orch.py select --role orchestrator --coordination <0|1|2> --available <provider:model,...>` and follow its `action:` line; log it with `log --role orchestrator --rubric <rubric>`.

**Per-phase effort**: keep `preferences.orchestrator.phase_effort` off until the ledger holds about 10 runs per model@effort. When enabled, run `orch.py select --role orchestrator --phase plan|review|supervise --current <base-rung>` at the phase boundary and follow its `action:` line. Use the base rung for escalation.

## Orchestrator's own quota

Keep coordinating on a usable model when the orchestrating conversation's own pool reaches `low` or is exhausted, selecting replacements through the **Orchestrator ladder**:

1. **Low threshold (before a forced stop)**: run `scripts/orch.py select --role orchestrator --coordination <0|1|2> --ref orchestrator-self` (this conversation's `coordination` score from the `references/selection.md` rubric) with the orchestrator's `low` pool omitted from `--available`. Switch now only on a `launch the orchestrator on …` action; on `hold until`, `ask`, `no usable model`, or `no tier match`, keep coordinating on the `low` pool and clear the entry with `scripts/orch.py followups --done orchestrator-self`.
2. **Exhausted (if this conversation can still run commands)**: run `scripts/orch.py exhaust <provider> "<error>" --self --coordination <0|1|2> --available <provider:model,...> --ref orchestrator-self` (add `--model` or `--group` per `references/quota-errors.md`) and follow its `action:` line; clear `orchestrator-self` with `scripts/orch.py followups --done orchestrator-self` after a resume completes. If the harness halted the turn, use [quota recovery from a tick](#quota-recovery-from-a-tick) or resume from durable state and follow the saved decision.
3. **Switch in place or hand off**: when `select`, `exhaust --self`, or `escalate --role orchestrator` names a target:
   - **Harness can switch this conversation**: apply its **Switch model in place** cell (`references/harnesses.md`). On T3 Code, branch on the provider instance:
     - **Same instance** (model or effort only): call `t3_thread_configure` omitting `threadId` with the target `modelSelection`, then call it with no arguments to read this thread's effective `modelSelection` (**verified**).
     - **Another instance**: the call fails while this thread has an active turn (**observed**), so switch from outside the turn. Record the target, this thread's ID, and its current `runId` in durable state, schedule one unbound one-shot `schedule_task` (`bindToCurrentThread: false`, `runAt` about 1 min ahead, `clientRequestId` `switch-<runId>-<attempt>`, attempt 1), and end the turn. That run reads the thread (`t3_thread_read` `limit: 1`); while a turn is running or queued it reschedules itself 1 min later with the next attempt, at most 3, then queues one message telling the thread the switch did not apply. Once the thread is idle, it calls `t3_thread_configure` with `threadId` and the target, reads the effective selection back with `threadId` only, and logs both as below from durable state (on a mismatch, it reconfigures and reads back again); once the effective selection matches the target and the thread has no running or queued turn, it sends one continue message (`clientRequestId` `continue-<runId>`). *Unverified* end to end; configuring an idle thread by `threadId` is the verified child path.

     Convert the effective selection to `provider:model@effort` (`references/harnesses.md`, **Requested vs effective model**, step 1). Log both with `scripts/orch.py log --event select --role orchestrator --surface conversation --complexity <c> --risk <r> --provider <p> --model <m> --effort <e> --rubric <rubric> --requested <target P:M@E> --effective <read P:M@E> --ref <item>`, where `--provider/--model/--effort` are the target. Handle a `warning: effective … differs` line, or a harness that cannot report the effective model, per step 3 of that `references/harnesses.md` section.
   - **Harness cannot switch its own model**: give the user the command from the harness's **Switch model in place** cell when that command can select the target model (e.g. Claude Code `/model` within Anthropic models); otherwise hand off durable state to a new conversation launched from a `role: orchestrator` spec with `scripts/orch.py launch <spec>` (**Launch and header contract**; follow `SKILL.md` Step 7 for `preferences.new_conversations`).
4. **Nothing usable (`hold until <time>`)**: pause the supervision tick as the `action:` line says, schedule this conversation's resume at `earliest_reset + 2m` per the **Scheduled resume** column (`references/harnesses.md`; or report the reset time when no scheduler exists) and refresh durable state (`references/supervision.md`).
5. **Replay input after quota recovery**: in the first usable turn after a switch, scheduled resume, or automatic renewal, run the managed handoff command from the launch header when present. Inspect the runs that failed on quota during the stop. Use the harness matrix's failed-run history (`references/harnesses.md`) to recover incoming scheduled or user messages. For each stable delivery ID, skip entries already resolved in the plan and check any effects before retrying. Process the remaining inputs in order, recording `replayed`, `already handled`, or `obsolete` with the reason. If the harness cannot recover an input, report the evidence gap and keep that run pending in the plan.

*Done when*: this conversation keeps coordinating with `orchestrator-self` cleared or has one resume scheduled or reported. A switched model is verified and logged or receives durable state in a handoff. After recovery, the plan accounts for the input of every quota-failed run during the stop.

### Quota recovery from a tick

On `action: recover orchestrator quota`, read the stopped run and confirm the thread is idle. For its `runId`, skip `processed` and replay a `pending` decision with the same idempotency keys. For a new stop, run `scripts/orch.py exhaust <provider> "<error>" --self --coordination <c> --available <pairs> --ref orchestrator-self --schedule <id>`. Save its action as `pending` before applying it.

- **Switch**: apply step 3 to the idle thread. Confirm the effective model or handoff, then send one resume with key `continue-<runId>` and the input replay step.
- **Hold**: confirm a one-shot resume at the printed time with key `resume-<runId>`, then pause the recurring tick. The one-shot queues a continuation with input replay if idle and re-enables the tick after the queue or an active turn is confirmed.

*Done when*: the plan marks the run `processed` after the switch or scheduled resume is confirmed. The next usable turn replays inputs as in step 5.

## Spec keys (`<name>.launch.yaml`)

Use a `<name>.launch.yaml` spec (`assets/orchestrator.launch.example.yaml`) whenever you open a new top-level conversation for an **orchestrator**, or for an **implementer** or **reviewer** that runs as its own top-level conversation (`surface: conversation` in `references/harnesses.md`). Store real specs and briefs in `~/.config/agent-orchestration/plans/` (outside git).

Use the [example spec](../assets/orchestrator.launch.example.yaml) as a starting point. Supply current `provider:model` discovery in the spec’s `available` list or via `orch.py launch --available <pairs>`. A nonempty list is required. Pass the implementing model in `implementer` for a reviewer.

## Launch and header contract

1. **Resolve**: run `scripts/orch.py launch <spec>` and follow its `action:` line.
2. **Dispatch**: use the generated payload for T3 Code. On other harnesses, pass its message and selected settings to the [new-conversation tool](harnesses.md#harness-matrix).
3. **Phase-boundary header**: at each phase boundary, the launched orchestrator repeats the launch header updated with the active rung and remaining escalations and budget.
4. **Phase receipts**: run the printed selection log with the verified effective model and effort. Use `@unknown` when the harness cannot verify effort. Use the header's closure command with `--outcome` at phase end. Add `--handback` for a handback. Use the same phase ref for the supervisor in snapshots. Inspect the result with `history --role orchestrator` and `ledger-check`.

*Done when*: the selected conversation is launched with verified settings and a recorded selection, or the launch decision has been applied.

## Codex CLI dispatch and scheduling

1. **Select** with `scripts/orch.py launch <spec> --harness codex --ref <item>`. Use the active account's discovery and verify its [Codex account binding](#codex-account-binding). Add `--resume <uuid>` to select for an idle session in its original working directory. Follow holds and staged actions before sending.
2. **Send** by running the payload's `command` field. It identifies the exact saved intent and rechecks selection and spend at the Codex process boundary using the local clock. Use `--now` to reproduce selection previews offline.
3. **Record** the printed `session:` with `item --thread=<id>` for managed work. Use the printed `ref:` for completion. Follow the [reconciliation action](codex-scheduling.md#reconcile-a-codex-dispatch) before retrying or continuing.

*Done when* the Codex attempt has a recorded selection or the printed action identifies what to resolve.

Use [Codex CLI scheduling](codex-scheduling.md) for a quota wakeup or periodic supervision. Use [manual preflight and read-back](harnesses.md#requested-vs-effective-model-after-every-dispatch) for interactive switches, T3 calls, and native subagent tools. Apply the action from `select` or `escalate` to those operations.

### Codex account binding

For each canonical pool, use `probe.kind: codex`, `probe.codex_home` (default `CODEX_HOME` or `~/.codex`) and `probe.codex_profile` (default `null` for the unprofiled account). The `codex` pool can infer its probe kind. Define named profiles in native Codex config and associate each home/profile with one pool. Use aliases for multiple offer IDs from the same account. `--codex-profile` confirms the configured profile for launch and identifies the original account for a timer.

Verify that the native home and profile belong to the selected pool. Accounts sharing a home, including the implicit default account, use saved quota because rollouts may lack account identity. Register each account with a separate home for automatic usage sampling.

Guarded sends bind the native config layers, including the named profile and its declared environment references. Clear ambient `OPENAI_*`, `AZURE_OPENAI_*` and Codex routing or credential overrides before preparing a guarded send. For configurations with environment references, use Python 3.11 or later.

*Done when* the native account is mapped to one canonical pool and the launch or timer command renders for that pool.
