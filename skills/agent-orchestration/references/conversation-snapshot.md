# Conversation snapshot

Run `scripts/orch.py tick --plans-dir <dir> --snapshot <file>` with one local JSON file covering every visible worker. Follow the closing `action:` line. For each block, send the listed steps, including each `Worker ID` line, to the conversation named on its indented `action:` line.

**Routing**. Record `Owner thread: <id>` in the plan or use the owner already recorded in its sibling `<slug>.threads.json` (`owner_thread` or a sole open thread with role `orchestrator`). An unassigned block goes to the tick caller for routing setup. Record worker IDs and harnesses with [item](supervision.md#items-table). Verify untagged workers individually or update their assignment before checking listing coverage.

## Input

Prefer the adapter for your harness below. For mixed harnesses, combine the normalized `threads` arrays and pass one private local file to `orch.py tick --snapshot <file>`. Use the same observation for status and timestamps. Keep adapter listing coverage only while its observations remain current.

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

Use the recorded assignment ID. Include `harness` when mixing sources and `wait_kind` (`command`, `approval`, or `provider-reset`) for a known active wait. Use a terminal outcome even if a newer run is active. Omit unknown pending-work observations.

## Refresh on demand

Run `scripts/orch.py board --mine <your-thread-id>` for your plans' alerts from the latest tick. Follow its action to see recovery steps, and confirm the worker's current status before applying them. The board keeps displaying current assignments after tick has claimed their alerts. Use a fresh listing when you need a new observation.

**T3 Code**. Call `t3_thread_list` with `allProjects: true`, `includeSubagents: true`, `settled: false`, and `limit: 100`. Save each JSON page with the request cursor as a top-level `cursor` field (use `0` for the first request). Pass each response's `nextCursor` to the next call until it is null.

```sh
scripts/orch.py tick --from t3 page-1.json page-2.json --mine owner-thread
scripts/orch.py snapshot --from t3 page-1.json page-2.json --out snapshot.json
```

**Codex CLI**. Use the [Codex dispatch receipt](orchestrator.md#codex-cli-dispatch-and-scheduling) to record the native UUID. Run the adapter on the open sessions directory for coverage of recorded Codex IDs, or pass individual rollout JSONL files for targeted observations, including archived or renamed rollouts.

```sh
scripts/orch.py tick --from codex "${CODEX_HOME:-$HOME/.codex}/sessions" --mine <owner-id>
scripts/orch.py snapshot --from codex /path/to/rollout.jsonl --out snapshot.json
```

Follow the tick action. Supply only verified quota resets.

An unmatched start only indicates that the rollout lacks a terminal event. Confirm liveness through the worker process or App Server before resuming. For sessions without rollouts, supply normalized App Server observations with `tick --snapshot`. Only use a quota reset supported by the error record or an independent quota probe.
