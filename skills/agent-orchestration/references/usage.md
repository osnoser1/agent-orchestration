# Local usage telemetry

## Capture

Opt in with `preferences.ledger.usage_enabled: true` in user assets. Keep source files and the ledger local. Use [Ledger policy](repo-policy.md#typed-fields) to disable capture or lower its size limits.

**Bulk capture**. Run the command for your source and follow its final `action:` line.

| Source | Command |
|---|---|
| Claude Code | `orch.py usage --from claude` |
| Codex | `orch.py usage --from codex --sessions <sessions-dir>` |
| T3 Code | `orch.py usage --from t3 --input <thread-export>` |

**T3 attribution.** Use the exact session export for scheduled capture. Set `export_path` to a file in a private local directory. Run these commands from the skill directory and follow the final `ok:` or `action:` line.

```sh
python3 scripts/orch.py export-sessions --from t3 --out "$export_path" &&
  python3 scripts/orch.py usage --from claude --map-from t3 "$export_path"
```

**New harness.** See [Session export adapter](#session-export-adapter) to add a source.

*Done when*: each import reports matched and unknown counts for newly recorded rows.

**Fresh-ledger replay.** Run the replay command in the final `action:` line, then use the same `--ledger` in `orch.py history`.

**Single-run capture (Codex, manual, T3)**. Run `python3 scripts/orch.py usage --from SOURCE --run-id ID --role ROLE`. For your own orchestrator turns, capture the previous terminal turn when the next turn begins. Add `--ref ITEM` to set its item label. Both capture modes accept `--repo-dir DIR` for the checkout that supplies the Ledger policy.

Choose one source per run and one bulk source per session. For a T3-hosted Claude Code or Codex session, prefer the harness transcript or rollout for its token counts. T3 run IDs cannot be matched to the request or turn IDs in those files. The first import for each source and run ID wins, including replays after ledger rotation.

Run `python3 scripts/orch.py history --usage` for coverage and means. Use `--hide-amounts` to share coverage alone. For multi-source attribution, use the exact T3 export above before considering window evidence. For fast-tier alerts, follow the decision from this command or `orch.py tick`.

## Session export adapter

1. **Export.** Read the harness's local session state in read-only mode. Follow `t3_session_export` in `scripts/orch_usage.py` for validation and skipped-row accounting. Emit the shared JSON shape `{"threads":[{"threadId":"app-thread","providerThreadId":"native-session"}]}` with one entry per distinct pair. Include every native session associated with a thread using the importer's `RUN_ID` format. Test a fixture with valid links and a malformed row.
2. **Import.** Wire the source into the `export-sessions` and `usage --map-from` handlers in `scripts/orch_usage_commands.py`, register its CLI options in `scripts/orch_cli_options.py`, and add its evidence reader in `scripts/orch_usage.py`. Use the shared JSON shape and pass the harness ID for plan attribution. Extend the adapter with window evidence when the source provides worktree, model and time. Round-trip the fixture through both commands.

*Done when*: the fixture produces valid pairs and a skipped count, and import tests prove exact attribution and reject ambiguous matches.

## Refresh calibration

Mark the first post-refresh run with `orch.py usage --refresh-from SOURCE:ID` or `--refresh` when the predecessor is unknown. Run `orch.py history --role orchestrator --context` and follow the final decision line.

- **Interpret** coverage before using the report to calibrate a threshold. Changes in model, workload, and cache may affect the comparison. The report leaves the [refresh policy](supervision.md#context-refresh-at-batch-boundaries) unchanged.

*Done when*: each observed refresh is marked on the first post-refresh turn and the report identifies the matched pairs and quality coverage.

### Quality signals

Record available quality evidence with `orch.py usage --quality rework=N|stall=N|missed_notice=N` (one signal and count per flag). Use zero for an assessed absence and omit unassessed signals. Run `orch.py history --context --quality-events` for the event-weighted view. Check coverage before drawing conclusions and keep related usage and events in the same ledger.
