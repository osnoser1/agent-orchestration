---
bump: minor
---

- `review-round` prints the exact `orch.py escalate` command once blocking findings attributed to one implementer on one item (`--ref`) in the same repository, counted since that implementer's last escalation, reach `preferences.escalation.findings`, and prints a `--cause rework` command for a redesign below that threshold; clean rounds print none. `escalate --cause findings --role implementer` without `--findings` derives the count from the same rounds.
