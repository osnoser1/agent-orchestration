# Conversation snapshot

Run `scripts/orch.py tick --plans-dir <dir> --snapshot <file>` with one local JSON file covering every visible worker. Follow the closing `action:` line. For each block, send the listed steps, including each `Worker ID` line, to the conversation named on its indented `action:` line. The tick claims displayed alerts once per recipient and worker per day using `preferences.board.nudge_timezone` (default `UTC`, project override `Board.nudge_timezone`). A repeat stall on the same day stays claimed. An item without a worker is claimed by plan and item. Use `--full` to claim beyond the compact caps in one pass.

**Routing**. Record `Owner thread: <id>` in the plan or use the owner already recorded in its sibling `<slug>.threads.json` (`owner_thread` or a sole open thread with role `orchestrator`). An unassigned block goes to the tick caller for routing setup. Worker IDs come from the plan's Items table. Dashboards use each alert's `observed_at` to show its age even if the tick stops running.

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
| `status` | `queued`, `running`, `waiting`, `idle` (no active run), or `unknown`. |
| `last_activity_at` | Latest activity or known wait clearance, as a timestamp with a UTC offset, or `null` if unknown. |
| `last_run_outcome` | `unknown`, `completed`, `failed`, `interrupted`, `cancelled`, or `quota`. Use the terminal outcome even when a newer run is active. The tick evaluates the current state first. |
| `reset_at` | Optional offset timestamp for a quota reset. |
| `pending_background_work` | Optional boolean for attached work still pending, including work detached from the latest run. Omit when unknown. |
| `wait_kind` | Optional `command`, `approval`, or `provider-reset` for a known active wait. |
| `work_type` | Optional lowercase slug for the inactivity bound. Defaults to `implementer`. See [stall bounds](supervision.md#supervision-loop). |

Use status and timestamps from the same observation. The tick skips invalid rows and ignores conflicting duplicate IDs. Its closing action names workers that need an observation. A known wait suppresses recovery. Active runs beyond the bound are slow. An idle worker past the bound is stalled while its assignment is in progress. A terminal outcome supplies the recovery step when background work is clear. A cancellation goes to the owning orchestrator for a decision.

## T3 Code adapter example

Collect unsettled threads across projects with `t3_thread_list`. If the tick names an unobserved ID, run a second listing pass with `settled: true`. Add the normalized rows for the missing IDs to the snapshot, then rerun the tick.

```javascript
const outcomes = {
  completed: "completed", failed: "failed", interrupted: "interrupted",
  cancelled: "cancelled", rolled_back: "interrupted",
};
const statuses = {
  preparing: "queued", starting: "queued", queued: "queued",
  running: "running", waiting: "waiting", idle: "idle",
};

function normalize(thread) {
  const outcome = outcomes[thread.status] ?? "unknown";
  const tasks = thread.pendingBackgroundTasks;
  const waiting = thread.blockedOnThreadWait || tasks?.some(task => task.awaited);
  return {
    id: thread.threadId,
    status: waiting ? "waiting" : statuses[thread.status] ?? (outcome === "unknown" ? "unknown" : "idle"),
    last_activity_at: thread.updatedAt ?? null,
    last_run_outcome: outcome,
    ...(Array.isArray(tasks) && {pending_background_work: tasks.length > 0}),
  };
}

async function collectSnapshot(listThreads, settled = false) {
  const threads = new Map();
  let cursor;
  do {
    // listThreads calls t3_thread_list and returns its structured response.
    const page = await listThreads({
      allProjects: true, includeSubagents: true, settled, limit: 100,
      ...(cursor != null && {cursor}),
    });
    for (const thread of page.threads) {
      if (!threads.has(thread.threadId)) threads.set(thread.threadId, normalize(thread));
    }
    cursor = page.nextCursor;
  } while (cursor != null);
  return {threads: [...threads.values()]};
}
```

Save the returned snapshot as JSON and run the tick. Use structured evidence to set `quota` and `reset_at`. The listing's generic failed status maps to `failed`.
