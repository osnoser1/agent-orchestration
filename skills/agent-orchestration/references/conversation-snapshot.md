# Conversation snapshot

Run `scripts/orch.py tick --plans-dir <dir> --snapshot <file>` with one local JSON file covering every visible worker. Follow the closing `action:` line. For each block, send the listed steps, including each `Worker ID` line, to the conversation named on its indented `action:` line. The tick claims displayed alerts once per recipient and worker per day using `preferences.board.nudge_timezone` (default `UTC`, project override `Board.nudge_timezone`). A repeat stall on the same day stays claimed. An item without a worker or with a worker missing from a complete open listing for its recorded harness is claimed by plan and item. Use `--full` to claim beyond the compact caps in one pass.

**Routing**. Record `Owner thread: <id>` in the plan or use the owner already recorded in its sibling `<slug>.threads.json` (`owner_thread` or a sole open thread with role `orchestrator`). An unassigned block goes to the tick caller for routing setup. Record worker IDs and harnesses with [item](supervision.md#items-table). Verify untagged workers individually or update their assignment before checking listing coverage. Dashboards use each alert's `observed_at` to show its age even if the tick stops running.

## Input

```json
{
  "threads": [
    {
      "id": "worker-1",
      "status": "idle",
      "last_activity_at": "2026-11-20T19:45:00Z",
      "last_run_outcome": "quota",
      "reset_at": "2026-11-21T09:00:00Z",
      "pending_background_work": false
    }
  ]
}
```

| Key | Value |
| --- | --- |
| `id` | Unique non-empty printable conversation ID without whitespace, commas or pipes. Use the same ID in `item --thread=<id>`. See [Board settings](repo-policy.md#board-settings) for the length limit. |
| `harness` | Source harness ID, such as `codex` or `t3`. Include it when combining listings from several harnesses. |
| `status` | `queued`, `running`, `waiting`, `idle` (no active run), or `unknown`. |
| `last_activity_at` | Latest activity or known wait clearance, as a timestamp with a UTC offset, or `null` if unknown. |
| `last_run_outcome` | `unknown`, `completed`, `failed`, `interrupted`, `cancelled`, or `quota`. Use the terminal outcome even when a newer run is active. The tick evaluates the current state first. |
| `reset_at` | Optional offset timestamp for a quota reset. |
| `pending_background_work` | Optional boolean for attached work still pending, including work detached from the latest run. Omit when unknown. |
| `wait_kind` | Optional `command`, `approval`, or `provider-reset` for a known active wait. |
| `work_type` | Optional lowercase slug for the inactivity bound. Defaults to `implementer`. See [stall bounds](supervision.md#supervision-loop). |

Use status and timestamps from the same observation. For a normalized snapshot file, tick skips invalid rows and ignores conflicting duplicate IDs. Its closing action names workers that need a verified observation. Adapter-generated `listing` metadata preserves open-listing coverage. Keep it only when the observations still cover that listing. A known wait suppresses recovery. Active runs beyond the bound are slow. An idle worker past the bound is stalled while its assignment is in progress. A terminal outcome supplies the recovery step when background work is clear. A cancellation goes to the owning orchestrator for a decision.

## Refresh on demand

Run `scripts/orch.py board --mine <your-thread-id>` for your plans' alerts from the latest tick. Follow its action to see recovery steps, and confirm the worker's current status before applying them. The board keeps displaying current assignments after tick has claimed their alerts. Use a fresh listing when you need a new observation.

**T3 Code**. Call `t3_thread_list` with `allProjects: true`, `includeSubagents: true`, `settled: false`, and `limit: 100`. Save each JSON page with the request cursor as a top-level `cursor` field (use `0` for the first request). Pass each response's `nextCursor` to the next call until it is null. The adapter accepts a structured result or a tool envelope containing `structuredContent`. For a single result, a null `nextCursor` and a `total` equal to the row count also establish coverage.

```sh
scripts/orch.py tick --from t3 page-1.json page-2.json --mine owner-thread
scripts/orch.py snapshot --from t3 page-1.json page-2.json --out snapshot.json
```

Replace `owner-thread` with your conversation ID. Use the first command to refresh the global board and claim recovery blocks for your plans. Omit `--mine` when routing blocks for all owners. Use the second command when you need reusable snapshot JSON for `tick --snapshot snapshot.json` or need to enrich observations with verified quota and reset details. Without `--out`, capture the JSON from stdout. Read notes and the decision line on stderr. Follow the closing action. A refresh action means more open pages are needed. A complete open listing routes missing workers to their item owners for outcome confirmation. The adapter keeps the newest `updatedAt` per ID and the first observation when timestamps tie. The listing's generic failed status maps to `failed`.

**Codex CLI**. Record the UUID from `codex exec --json` event `thread.started` in `item --thread=<id> --thread-harness=codex`. Run the adapter on the open sessions directory for coverage of recorded Codex IDs, or pass individual rollout JSONL files for targeted observations, including archived or renamed rollouts.

```sh
scripts/orch.py tick --from codex "${CODEX_HOME:-$HOME/.codex}/sessions" --mine <owner-id>
scripts/orch.py snapshot --from codex /path/to/rollout.jsonl --out snapshot.json
```

Follow the tick action. Directory inputs to tick scan rollout names for in-progress assignments. Snapshot scans all rollout files in the supplied directories. For mixed harness plans, combine the normalized `threads` arrays into one file and pass it to `tick --snapshot`.

An unmatched start only indicates that the rollout lacks a terminal event. Confirm liveness through the worker process or App Server before resuming. For sessions without rollouts, supply normalized App Server observations with `tick --snapshot`. Only use a quota reset supported by the error record or an independent quota probe.
