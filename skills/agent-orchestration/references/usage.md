# Local usage telemetry

## Capture

Set `preferences.ledger.usage_enabled: true` in user assets to opt in (default `false`). `preferences.ledger.usage_source_bytes` defaults to `67108864` bytes per input file. `preferences.ledger.usage_max_rows` defaults to `10000` usage rows across the active ledger and its numbered archives. At capacity, raise the limit or select a fresh ledger with `--ledger` to resume capture. Project [Ledger policy](repo-policy.md#typed-fields) can disable capture or lower either limit.

**Bulk capture**. Run `python3 scripts/orch.py usage --from codex --sessions ~/.codex/sessions` or `python3 scripts/orch.py usage --from t3 --input FILE` and follow the `action:` line. Codex scans rollout files recursively. Use `--since ISO` with a UTC offset to include only turns that ended at or after that time. T3 accepts a thread read or a thread list with per-thread `recentRuns`. Thread summaries provide no run evidence. Role and item labels come from recorded plan threads when identifiable, with role `unknown` otherwise. Use `--plans-dir DIR` if the plans live outside the assets directory.

**Single-run capture**. Run `python3 scripts/orch.py usage --from SOURCE --run-id ID --role ROLE`. For your own orchestrator turns, capture the previous terminal turn when the next turn begins. Add `--ref ITEM` to set its item label. Both capture modes accept `--repo DIR` for the checkout that supplies the Ledger policy.

| Source | Input and identity |
|---|---|
| Codex | `--from codex --input FILE` with the rollout JSONL and the requested turn ID. The importer uses start and terminal events, cumulative token-count deltas, and the last request's context input. Repeated cumulative snapshots contribute once. |
| Manual | `--from manual` when the harness provides no readable usage source. Use a stable, namespaced run ID if the harness IDs are only locally unique. |
| T3 Code | `--from t3 --input FILE` with a JSON object containing `recentRuns` from `t3_thread_read`, and the terminal `runId`. Keep `thread.threadId` with `recentRuns` for attribution when saving a thread read. Duration is available from start and completion timestamps. The adapter accepts numeric fields when an export carries per-run `usage` (`inputTokens`, `outputTokens`, `cachedInputTokens`, `cacheWriteInputTokens`, `durationMs`, `contextInputTokens`, `contextCachedInputTokens`, `contextWindow`). A thread read without those fields leaves token amounts unknown. |

Choose one source per run and one bulk source per session. T3 run IDs and Codex turn IDs differ, so importing both for a T3-hosted Codex session counts each run twice. Prefer Codex rollouts when available for their token counts. The first import for each source and run ID wins, including replays after ledger rotation. A bulk import can record the usable runs before reporting an incomplete rollout or a full ledger. Rerun after resolving the condition.

*Done when*: the final `ok:` or `action:` line confirms capture succeeded, the runs were already recorded, or capture is disabled.

Each metric carries `observed`, `estimated`, or `unknown` provenance. Add `--estimate FIELD=N` for a missing metric with a numeric estimate. Input counts include cache hits. Use `context_input_tokens` and `context_cached_input_tokens` for the last request's prefix and hits, distinct from the whole run's totals. T3 records the requested model separately. The effective model is unknown when `executedModel` is missing. Use `--model MODEL` to supply an independently verified effective model. The effective window comes from the harness first and the catalog's `context_window` as a fallback. Each known window records its source.

To estimate cost, add `usage_usd_per_million` to the model in the catalog or local catalog, with rates for `uncached_input_tokens`, `cached_input_tokens`, and `output_tokens`. Optionally include a `cache_write_input_tokens` surcharge. Any required missing count makes the USD estimate unknown. Apply rates to the harness-reported token counts. Subscription selection still uses quota probes.

Usage rows store metrics with provenance, timestamps, hashed run identities, and attribution (role, item label and model when available). Keep source files local. Run `python3 scripts/orch.py history --usage` for coverage and means. Filter by `--ref ITEM`, `--role ROLE`, or `--last N` in capture order. Add `--by model` for per-model coverage and means or `--hide-amounts` to share coverage alone.

## Refresh calibration

- **Record** the first terminal turn after an applied refresh with `--refresh-from SOURCE:ID` for the turn immediately preceding it. Use `--refresh` when the predecessor is unknown. On each assessed turn, pass `--quality rework=N`, `--quality stall=N`, or `--quality missed_notice=N` for attributable signals. Use zero for an assessed absence and omit a signal when assessment is unavailable.
- **Compare** with `python3 scripts/orch.py history --role orchestrator --context`. The report pairs explicitly linked turns and averages each metric over pairs that have both values. Quality uses quartiles of last-request input as a share of the model window, with separate buckets for missing data. Each quality fraction uses assessed turns as its denominator. Add `--hide-amounts` to share coverage and quality without token or USD means.
- **Interpret** coverage before using the report to calibrate a threshold. Changes in model, workload, and cache may affect the comparison. The report leaves the [refresh policy](supervision.md#context-refresh-at-batch-boundaries) unchanged.

*Done when*: each observed refresh is marked on the first post-refresh turn and the report identifies the matched pairs and quality coverage.
