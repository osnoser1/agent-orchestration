# Quota probes, thresholds, and error parsing

## Automatic probe (`scripts/orch.py probe`)
Run `python3 scripts/orch.py probe --available <pairs>` and follow its `action:` line. Configure the account and backend in [assets](../assets/assets.example.yaml).
Use the thresholds from [assets](../assets/assets.example.yaml). For a provider marked `manual_reset: true`, a threshold-only reading stops at `low`. Record an actual limit with `orch.py exhaust`.

## Reactive error parsing (`scripts/orch.py exhaust`)

Run `scripts/orch.py exhaust <provider> "<error>"` and follow its `action:` line. For a model-group limit, pass `--model <id>` or `--group <name>`. For an individual model limit, pass `--model <id>` and preserve the provider's error wording. Pass the original selection arguments to recover in the same call, or use [self-recovery](orchestrator.md#orchestrators-own-quota) for the coordinating conversation.

The signal uses the harness thread ID when available; otherwise `exhaust` prints a generated run ID. Without a harness thread ID, repeat `--run-id <printed id>` on later reports from the same conversation so retries do not count as recurrence. Pass `--ref` to group reports by item. Capacity errors require `--model` (pass `--run-id` to deduplicate cooldown reports): `exhaust` records a model-only cooldown (5, 10, then 20 minutes, capped). A successful completion or 60 minutes without a failure resets it; set `preferences.capacity.decay_minutes` to override the window. Extend the case-insensitive literal matches with `preferences.capacity.patterns`; override the steps with `preferences.capacity.backoff_minutes`. Quota-limit messages keep their reset or one-hour default.

For time-only messages without a zone, set `preferences.quota_reset_timezone` to the provider's IANA timezone and run `orch.py check`.
