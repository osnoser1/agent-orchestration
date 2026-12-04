# Local usage telemetry

## Capture

Set `preferences.ledger.usage_enabled: true` in user assets to opt in (default `false`). `preferences.ledger.usage_source_bytes` defaults to `67108864` bytes per input file. `preferences.ledger.usage_max_rows` defaults to `10000` usage rows across the active ledger and its numbered archives. At capacity, raise the limit or select a fresh ledger with `--ledger` to resume capture. Project [Ledger policy](repo-policy.md#typed-fields) can disable capture or lower either limit. Save the policy file as UTF-8.

**Bulk capture**. Run the command for your source and follow its final `action:` line.

| Source | Command and evidence |
|---|---|
| Claude Code | `python3 scripts/orch.py usage --from claude` scans JSONL recursively under `~/.claude/projects` by default. Set `CLAUDE_CONFIG_DIR` to use its `projects` directory, or pass `--sessions DIR` to select the directory directly. One row per request ID (message ID when the request ID is absent). Repeated content blocks in a file use the first usage-bearing row’s counts and timestamp. The first imported copy sets attribution, including when a resumed session copies the request. Transcript-generated synthetic responses are skipped. |
| Codex | `python3 scripts/orch.py usage --from codex --sessions ~/.codex/sessions` scans rollout JSONL recursively. Each terminal turn supplies one row. |
| T3 Code | `python3 scripts/orch.py usage --from t3 --input FILE` accepts a thread read or a thread list with per-thread `recentRuns`. Each terminal run supplies one row. |

Add `--since ISO` with a UTC offset to keep Claude responses or Codex turns at or after the cutoff. Role and item labels come from recorded plan threads when identifiable, with role `unknown` otherwise. Claude uses the session ID for the main conversation and attributes sidechains independently by agent ID. Use `--plans-dir DIR` if the plans live outside the assets directory.

**T3 attribution.** Use the exact session export for scheduled capture. Set `export_path` to a file in a private local directory. Run these commands from the skill directory and follow the final `ok:` or `action:` line.

```sh
python3 scripts/orch.py export-sessions --from t3 --out "$export_path" &&
  python3 scripts/orch.py usage --from claude --map-from t3 "$export_path"
```

Apply the same `--map-from t3 "$export_path"` to the Codex command and to each Claude projects directory you capture. The exporter reads the local provider-thread projection in read-only mode. The default database is `~/.t3/userdata/statev2.sqlite`. Use `--state-db FILE` for a different installation. An app thread can own several sessions. It skips invalid rows and reports their count. A skipped share above `preferences.ledger.session_export_skip_ratio` (default `0.1`) emits an `action:` after writing the usable export. The share is invalid rows divided by invalid and valid rows before deduplication. Rows explicitly awaiting a native session are outside that calculation.

**New harness.** See [Session export adapter](#session-export-adapter) to add a source.

**Window inference.** Supplement the export with saved `t3_thread_read` results by passing both kinds of file to `--map-from t3 FILE [FILE ...]`. Use reads alone when the export is unavailable. Use `t3_thread_list` to discover plan threads and other threads sharing their worktrees. Include all relevant pages and reads. A thread read contains at most its latest 50 runs. For sessions absent from the exact mapping, including older sessions of exported threads, the adapter requires a unique session-to-thread pairing by exact worktree path and model ID within the supplied time windows. It uses run start and completion times or, for listings without run data, thread creation and update times. The comparison uses the Claude main assistant response time or the Codex turn start. A window with activity from an explicitly mapped session of that thread is reserved for the explicit mapping. Codex rollouts marked as subagents keep their own identity and supply no window evidence. Usage stores the terminal event time for the history join. Native plan attribution takes precedence. For an exact session ID shared by several app threads, attribution requires exactly one thread that resolves to a plan role or item. Omit `--map-from` to capture without T3 attribution.

**Incomplete transcripts.** A malformed final line without a newline in a recently modified transcript is counted as live. The scan keeps the complete prefix for attribution. Set `preferences.ledger.usage_live_seconds` to change the maximum age (default `300`, `0` disables live-tail handling). Other incomplete or oversized files suppress inference because their missing evidence could make a candidate ambiguous. Follow the final `action:` line to replay with `--skip-incomplete` or include oversized files by raising the byte limit. With `--skip-incomplete`, the scan excludes usage rows from damaged files and uses any recoverable evidence from those files to veto an ambiguous inference. A match requires evidence in a usable file. The summary flags the risk from evidence that could not be recovered.

*Done when*: each import reports matched and unknown counts for newly recorded rows.

**Fresh-ledger replay.** The summary counts newly written matches and reports input repeats separately from rows already in the ledger. Previously imported rows keep their first attribution. Run the replay command in the final `action:` line, then pass the same `--ledger` to `history`. Run this Claude Code example with the same `export_path` in one shell call.

```sh
usage_ledger=$(mktemp) &&
  python3 scripts/orch.py usage --from claude --map-from t3 "$export_path" --ledger "$usage_ledger" &&
  python3 scripts/orch.py history --role orchestrator --context --ledger "$usage_ledger"
```

The replay appends only to the selected ledger. *Done when*: the replay reports the newly matched rows and the context report uses the same file.

A bulk import can record usable runs before reporting an incomplete JSONL file or a full ledger. Claude and Codex skip files above the byte limit. Follow the final action to include them on replay.

**Single-run capture (Codex, manual, T3)**. Run `python3 scripts/orch.py usage --from SOURCE --run-id ID --role ROLE`. For your own orchestrator turns, capture the previous terminal turn when the next turn begins. Add `--ref ITEM` to set its item label. Both capture modes accept `--repo DIR` for the checkout that supplies the Ledger policy.

| Source | Input and identity |
|---|---|
| Codex | `--from codex --input FILE` with the rollout JSONL and the requested turn ID. The importer uses start and terminal events, cumulative token-count deltas, and the last request's context input. Repeated cumulative snapshots contribute once. |
| Manual | `--from manual` when the harness provides no readable usage source. Use a stable, namespaced run ID if the harness IDs are only locally unique. |
| T3 Code | `--from t3 --input FILE` with a JSON object containing `recentRuns` from `t3_thread_read`, and the terminal `runId`. Keep `thread.threadId` with `recentRuns` for attribution when saving a thread read. Duration is available from start and completion timestamps. The adapter accepts numeric fields when an export carries per-run `usage` (`inputTokens`, `outputTokens`, `cachedInputTokens`, `cacheWriteInputTokens`, `durationMs`, `contextInputTokens`, `contextCachedInputTokens`, `contextWindow`). A thread read without those fields leaves token amounts unknown. |

Choose one source per run and one bulk source per session. For a T3-hosted Claude Code or Codex session, prefer the harness transcript or rollout for its token counts. T3 run IDs cannot be matched to the request or turn IDs in those files. The first import for each source and run ID wins, including replays after ledger rotation.

*Done when*: the final `ok:` or `action:` line confirms capture succeeded, the runs were already recorded, capture is disabled, or only oversized files were skipped.

Each metric carries `observed`, `estimated`, or `unknown` provenance. For single-run capture, add `--estimate FIELD=N` to supply a missing metric or `--model MODEL` to supply an independently verified effective model. T3 records the requested model separately and gets the effective model from `executedModel`. The effective window comes from the harness first and the catalog's `context_window` as a fallback. Each known window records its source.

Input counts include cache hits. The context metrics `context_input_tokens` and `context_cached_input_tokens` describe the last request in each row. A Claude Code row represents one request, so its context and total input use the same count. Claude Code's total adds fresh, cache-read, and cache-creation input and stays unknown when any component is missing.

To estimate cost, add `usage_usd_per_million` to the model in the catalog or local catalog, with rates for `uncached_input_tokens`, `cached_input_tokens`, and `output_tokens`. Optionally include a `cache_write_input_tokens` surcharge. Any required missing count makes the USD estimate unknown. Use a cache-write surcharge relative to the uncached rate, which already applies to cache-creation input. Subscription selection still uses quota probes.

Usage rows store metrics with provenance, timestamps, hashed run identities, and attribution. Orchestrator rows also keep the hashed thread identity and repository when known. Keep source files local. Run `python3 scripts/orch.py history --usage` for coverage and means. Filter by `--ref ITEM`, `--role ROLE`, or `--last N` in capture order. Add `--by model` for per-model coverage and means or `--hide-amounts` to share coverage alone.

**Service tier.** Run `orch.py history --usage` or `orch.py tick` and follow the final decision. History records one friction row per affected thread and recommends a switch for a newly flagged active thread whose latest tier is fast. It groups closed, unconfirmed, and previously recorded threads in a note. Tick uses the latest known tier and current approval for active threads. Set `preferences.usage.flag_unapproved_fast: false` to disable run alerts and friction rows (default `true`, [repo override](repo-policy.md#contract)).

**Approval.** A pool with `service_tier: fast` has standing approval. The ledger leaves the quota weight unknown when the catalog has no multiplier. History flags fast usage after a temporary approval expires, including runs that straddle the deadline. Ambiguous native attribution with mixed approvals appears in a grouped note. The catalog lists case-insensitive standard names in `quirks.<pool-or-backend>.standard_service_tiers`. Other reported values are fast. Override the list in `catalog.local.yaml`. The default-config checks in `check`, `probe`, and `tick` read Codex `config.toml` (including its selected profile) and Claude `settings.json`. Follow their note while a grant is active and the restore action after expiry.

**Evidence.** Codex captures `thread_settings_applied.thread_settings.service_tier` at turn start, Claude uses response `usage.speed`, and T3 uses the effective tier when exported. For pools absent from assets, T3 resolves standard tier names by the run's driver or catalog model family. Tiered rows can carry a thread ID and provider pool for the switch action. Keep the ledger local. Re-import into a fresh ledger to recover tiers for earlier captures.

## Session export adapter

1. **Export.** Read the harness's local session state in read-only mode. Follow `t3_session_export` in `scripts/orch_usage.py` for validation and skipped-row accounting. Emit the shared JSON shape `{"threads":[{"threadId":"app-thread","providerThreadId":"native-session"}]}` with one entry per distinct pair. Include every native session associated with a thread using the importer's `RUN_ID` format. Test a fixture with valid links and a malformed row.
2. **Import.** Register the source in the `export-sessions` and `usage --map-from` paths in `scripts/orch_core.py` and wire its evidence reader in `scripts/orch_usage.py`. Use the shared JSON shape and pass the harness ID for plan attribution. Extend the adapter with window evidence when the source provides worktree, model and time. Round-trip the fixture through both commands.

*Done when*: the fixture produces valid pairs and a skipped count, and import tests prove exact attribution and reject ambiguous matches.

## Refresh calibration

- **Record** with single-run capture. Mark the first terminal turn after an applied refresh with `--refresh-from SOURCE:ID` for the turn immediately preceding it. Use `--refresh` when the predecessor is unknown. On each assessed turn, pass `--quality rework=N`, `--quality stall=N`, or `--quality missed_notice=N` for attributable signals. Use zero for an assessed absence and omit a signal when assessment is unavailable.
- **Compare** with `python3 scripts/orch.py history --role orchestrator --context`. The report pairs explicitly linked turns and averages each metric over pairs that have both values. Quality groups last-request input by window-share quartile or missing data. Each bucket reports observed and derived fractions. Add `--quality-events` for the event-weighted view. Follow the final `action:` if the data is sparse. Add `--hide-amounts` to share coverage and quality without token or USD means.
- **Fill window gaps** by following the report's `action:` when the missing-window share exceeds `preferences.ledger.context_unknown_window_ratio` (default `0.5`). The report resolves rows with no stored window against the current catalog, including `catalog.local.yaml` next to the active assets file. Rerun the report to apply the updated catalog to existing rows.
- **Interpret** coverage before using the report to calibrate a threshold. Changes in model, workload, and cache may affect the comparison. The report leaves the [refresh policy](supervision.md#context-refresh-at-batch-boundaries) unchanged.

*Done when*: each observed refresh is marked on the first post-refresh turn and the report identifies the matched pairs and quality coverage.

### Quality signals

- **Observed** counts assessed turns with a positive `--quality` count over all manually assessed turns, including explicit zeros.
- **Derived** divides positive turns by eligible turns for each signal. A turn needs a recorded end time, a compatible scope and a complete observation window. The first record of any configured type opens coverage for that signal in the scope. Turns ending before it stay ineligible even if their window includes that record. Eligible turns can receive positives from every configured type. The coverage line gives each signal's earliest applicable date in UTC. A bucket with zero eligible turns reads `n/a`. Read the rates as associations and check logging coverage before inferring a quality change.
- **Event-weighted** divides matching positive events by all matching events of configured types for that signal. A ledger event counts once per bucket if at least one eligible selected turn matches it, even if it joins through several scopes. An event can count in multiple buckets, so the bucket totals cannot be added. The view is off by default (`preferences.history.quality_events: false`). Use `--quality-events` or `--no-quality-events` to override it for a report. The turn-based comparison and coverage checks still apply.
- **Join** uses the interval from turn end through `preferences.history.quality_window_minutes` minutes later (default `30`), inclusive. Thread events require agreement when both rows name an item. Repository and item events also reach the plan owner when the current Items tables identify one owner for that scope. Use `history --plans-dir DIR` for plans outside the assets directory. Legacy item labels without a stored repository require a unique repository in the ledger. Repeated events count once per turn and signal. `--ref` and `--last` select turns while the report scans events and archives.
- **Map** with `preferences.history.quality_signals` in [example assets](../assets/assets.example.yaml). Defaults treat review findings, regressions, design gaps, and rework/findings escalations as rework. Completion outcomes `rework` and `stall` map directly. Context-cap friction maps to stall. Stalled-tick claims and stale or lagging plan nudge claims map to missed notice. Replace the mapping to tune the proxies. A selector combines an event with field/value pairs, for example `friction.category.no-ops.severity.P1: stall`. An empty mapping disables derivation. Run `python3 scripts/orch.py check` to validate overrides.
- **Collect** the quality events and usage turns in the same ledger. With `preferences.ledger.usage_enabled: true` (default `false`, subject to the project's Ledger policy), newly claimed stalled-tick crossings and board nudges add timestamped events to the default ledger. Older tick and nudge state files supply no historical claim series. Use a private copy of the event ledger for fresh usage replays that need derived signals. A usage-ledger write failure warns during the claim. Restore ledger access for future claims.
- **Compare** a signal when one provenance has at least `preferences.history.quality_min_turns` assessed or eligible turns in each of two numeric buckets and at least that many positives across covered buckets (default `5`). The coverage line names sparse signals. If identity is missing, use the printed fresh-ledger command. Set the shell positional arguments with `set --` and the original capture flags when the source needs custom paths or T3 mapping. If events are missing in range, follow the logging action, then collect eligible turns. A sparse `ok:` completes the report with fewer eligible turns or positives than the comparison minimum.

*Done when* the report gives the per-bucket denominators and either identifies the sparse signals or confirms sufficient coverage.
