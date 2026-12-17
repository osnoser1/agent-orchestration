# Plain-language fallback updates to assets

Automatic probes (`scripts/orch.py probe`) maintain usage percentages and reset times. Use these manual edits for facts no local tool exposes (plan cancellations, renewal dates, manual resets, new providers, or user workflow preferences):

| User says | Update in `assets.yaml` |
|---|---|
| "I cancelled X" / "X ends on `<date>`" | `policy: ending`, `renews: <date>` |
| "X is use-it-or-lose-it" | `policy: spend-first` |
| "I added provider Y" | add entry with discovery `id` and optional `probe:` config |
| "the harness rejects an effort on X" | Set X’s `providers[].efforts` to its offered effort names (default: all catalog-rated efforts). Selection skips X when its offered set alone prevents reaching the tier. |
| "stop using provider Z" | Set the provider's `policy: avoid` or remove its entry. |
| "stop using model Z everywhere" | Add its catalog ID or alias to base `preferences.models.avoid` (default `[]`). |
| "keep pay-per-use off" (default) | mark billed-per-token entries `pay_per_use: true`, `policy: avoid` |
| "delegate design/taste checkpoints" / "ask me on design checkpoints" | `preferences.design_checkpoints: delegate` (or `ask`, default `ask`) |
| "stage below-tier work" / "wait for tier reset" / "proceed below tier" | `preferences.below_tier: stage` (or `wait` / `proceed`, default `stage`) |
| "Use anything on X until its reset" | Append `{target: "X:*", until: reset}` to `preferences.approved_emergency` (default `[]`). |
| "Use model X only for hard, high-risk work" | Append `{target: X, when: {complexity: [hard], risk: [high]}}` to `preferences.approved_emergency`. |
| "Use model X until the provider's next reset, even if it slips" | Append `{target: X, until: next-reset}` to `preferences.approved_emergency`. |
| "Fast/ultrafast on X until the next reset" | Set X's `providers[].service_tier: fast-when-approved` and append `{target: X, tier: ultrafast, until: next-reset}` to `preferences.approved_fast`. Use `tier: fast` for fast only. |
| "Fast mode on X until tonight" | Set X's `providers[].service_tier: fast-when-approved` and append `{target: X, until: "<ISO 8601 timestamp with offset>"}` to `preferences.approved_fast` (default `[]`). |
| "skip `<evidence>` unless the task is about it" / "always include `<evidence>`" | `preferences.evidence: "<prioritized and deprioritized evidence>"` |

`preferences.evidence_store` configures the best-effort artifact store. Auto mode with no store and disabled mode stay quiet. A timeout kills the store process and the local command continues.

Providers and groups can each carry `policy`. The most restrictive applicable policy wins. A provider's `policy: avoid` excludes the entire provider. A model in `preferences.models.avoid` is excluded across providers, including from quota fallbacks. `dispatch-check` holds when either the target or observed model matches.

When replacing policy-only groups that enforce a global ban, add their models to the avoid list and remove those groups before the next probe. Run `orch.py check` to find overlapping groups and unresolved list entries. Keep a deliberate entry for a future catalog addition.

For a user-reported account reset or low quota, run `orch.py status <provider> ok|low` and follow its final line. Set `manual_reset: true` when the owner can reset the subscription manually. See the [probe behavior](quota-errors.md#automatic-probe-scriptsorchpy-probe).

On quota exhaustion, follow the action from `orch.py exhaust` or `orch.py select`. For a confirmed reset that covers a quota group or model cap, also clear that scope's exhaustion fields in assets.

To record manually observed quota, enter `used_percent`, `window`, `resets_at`, and `observed_at` per window in `windows`. Use a known duration such as `5h`, `daily`, `7d`, or `monthly`. For a single window, the provider or group fields also work. Set `observed_at` to the time of the provider’s utilization reading.

Claude spend-cap probes record a monthly window and any daily or weekly sub-caps. When standard windows are present, spend windows are informational and do not affect eligibility or pacing. When the response has no reset time, the window has no `resets_at`. Set the optional provider `resets_day` to a day from 1 through 31 to record a known monthly reset day in its spend note; it has no default and does not invent a reset time.

## Runtime overrides

Upgrade every skill copy before adding `preferences.runtime`. Older checks suggest removing even a Python rollback pin. Installed commands still run in Python.

An explicit `python` in `preferences.runtime.engine` or `AO_ENGINE` wins. This keeps a rollback pin effective even if a harness still exports a stale value. Otherwise a nonempty `AO_ENGINE` wins for that process. With neither set, the default is `python`. Empty variables inherit the [assets settings](../assets/assets.example.yaml).

Native is preferred by default. Either `preferences.runtime.native: false` or `AO_NATIVE=0` disables it. A stale `AO_NATIVE=1` cannot undo a false pin.

**Rollback.** Set `preferences.runtime.engine` to `python` for all commands or `preferences.runtime.native` to `false` to disable only native execution. Run `orch.py check` in each harness. For each conflict, run the reported `unset AO_ENGINE` or `unset AO_NATIVE` and remove that export from the harness. Rerun the check to confirm the conflict cleared. To keep only hooks on Python, prefix the hook command with `AO_ENGINE=python` and leave the harness environment unchanged.

## Approval windows

Use a target string or a map with `target` and optional `until`. Omit `until` for a standing grant.

For either grant type, use `when` for task-specific approval. List the allowed values under `complexity`, `risk`, or `role`, and set `min_headroom` to the minimum percentage free in the provider's tightest standard quota window. Omit any condition the owner left unrestricted. `select` and `escalate` report a skipped grant in a `note:`. A headroom condition uses the last recorded quota reading and requires known usage.

For a fixed deadline, use an ISO 8601 timestamp with an offset. Use `reset` or a window selector like `reset:7d` for a quota-window grant. For either selector, `orch.py probe` saves the next scheduled reset as a fixed deadline.

Use `until: next-reset` to wait for an observed reset. All reset grants stay inactive until probe binds them. Add `backstop: "<ISO 8601 timestamp with offset>"` to set a hard deadline.

- **Early reset.** Probe ends the grant as soon as a matching window's `resets_at` moves later by more than 60 seconds or usage falls by at least `preferences.approvals.reset_drop_margin` percentage points (default `20`) from the initial reading.
- **Delayed reset.** The grant can stay active past the scheduled reset only while the probe keeps reporting the window. If the probe drops the expired window and emits a `reset` sample, the grant ends at the first probe at or after the scheduled time. Even a smaller usage drop then signals a reset.

Let probe record the initial quota readings in `bound`. If `check` reports an invalid binding, remove the grant and ask the owner for a new approval.

For `approved_fast`, omitted `tier` means `fast` (provider `priority`). A grant sets the maximum speed. Use the `service_tier=` from `select`, which falls back to `default` with an advisory when the provider or model lacks the granted tier. Catalog models default to `service_tiers: [default, fast]`. Declare `service_tiers: [default, fast, ultrafast]` only for models that expose ultrafast.

Run `orch.py check` and follow its final line, then run `orch.py probe`. Keep the provider's persistent default at standard speed and [verify the dispatch](harnesses.md#verify-dispatch) against the active grants.

Edit `assets.yaml` in place, preserve comments, update top-level `updated`, and confirm in one line. When the file is missing, seed it from `assets/assets.example.yaml` with only the providers the user named. Keep personal data outside git repositories.

**Slice routes (dry run).** `preferences.runtime.slice_overrides` defaults to `{}`; set a slice ID to `node` or `native` to model an override. No runtime dispatch uses it yet. To inspect a candidate, pipe JSON with `assets` (containing `preferences.runtime.slice_overrides`), `node_slices` (default `[]`), `native_available` (boolean, true only for a working parity-green target), and the complete `slices` list to `python3 skills/agent-orchestration/scripts/orch_slice_resolver.py`. The caller supplies target availability and release exclusions; exclusions and unavailable native targets force Node. Invalid entries produce removal instructions while valid siblings remain effective.
