# Plain-language fallback updates to assets

Automatic probes (`scripts/orch.py probe`) maintain usage percentages and reset times. Use these manual edits for facts no local tool exposes (plan cancellations, renewal dates, manual resets, new providers, or user workflow preferences):

| User says | Update in `assets.yaml` |
|---|---|
| "The subscription reset" | `status: ok`; clear `exhausted_until`, `status_note`, `unparsed` (`orch.py status <provider> ok`) |
| "I cancelled X" / "X ends on `<date>`" | `policy: ending`, `renews: <date>` |
| "I have a reset for X" | `manual_reset: true` on provider X (probe thresholds cap at `low` until `orch.py exhaust` records a limit error) |
| "X is almost out" | `status: low` (`orch.py status <provider> low`) |
| "X is use-it-or-lose-it" | `policy: spend-first` |
| "I added provider Y" | add entry with discovery `id` and optional `probe:` config |
| "stop using Z" | `policy: avoid` (or remove entry) |
| "keep pay-per-use off" (default) | mark billed-per-token entries `pay_per_use: true`, `policy: avoid` |
| "delegate design/taste checkpoints" / "ask me on design checkpoints" | `preferences.design_checkpoints: delegate` (or `ask`, default `ask`) |
| "stage below-tier work" / "wait for tier reset" / "proceed below tier" | `preferences.below_tier: stage` (or `wait` / `proceed`, default `stage`) |
| "Use anything on X until its reset" | Append `{target: "X:*", until: reset}` to `preferences.approved_emergency` (default `[]`). |
| "Use anything on X until its weekly reset" | Use `until: "reset:7d"` in that grant. The suffix selects the observed `window`. |
| "Fast mode on X until tonight" | Set X's `providers[].service_tier: fast-when-approved` and append `{target: X, until: "<ISO 8601 timestamp with offset>"}` to `preferences.approved_fast` (default `[]`). |
| "skip `<evidence>` unless the task is about it" / "always include `<evidence>`" | `preferences.evidence: "<prioritized and deprioritized evidence>"` |

On quota exhaustion, follow the action from `orch.py exhaust` or `orch.py select`. For a confirmed reset that covers a quota group or model cap, also clear that scope's exhaustion fields in assets.

Quota probes save each reported active window with its `used_percent`, `window`, `resets_at`, `observed_at`, and `status` in `windows` on the provider or model group. Summary fields remain available for existing readers. To record manually observed quota, use those fields for each window, or put them on the provider or group for a single window. Use a known duration such as `5h`, `daily`, `7d`, or `monthly`, and set `observed_at` to the time of the provider's utilization reading.

**Approval windows.** Both lists accept a target string or a map with `target` and optional `until`. Use an ISO 8601 timestamp with an offset for a fixed deadline or omit `until` for a standing grant. Run `orch.py check` to catch invalid fields, unknown reset windows, and unlisted provider targets. Then run `orch.py probe` and follow its `action:` line. Probe removes expired grants (keeping their deadlines while the provider default remains fast) and activates `reset` grants by saving the earliest future `resets_at` for the matching pool or group and window. `select` reports pending grants that would change its decision. Apply a fast grant with `until` through the [dispatch tier option](harnesses.md#service-tier-at-dispatch). Keep the provider's persistent default at standard speed.

Edit `assets.yaml` in place, preserve comments, update top-level `updated`, and confirm in one line. When the file is missing, seed it from `assets/assets.example.yaml` with only the providers the user named. Keep personal data outside git repositories.
