# Harness settings

Pass `--available <pairs>` from current discovery wherever the command accepts it. Use `orch.py --harness <id> <command>` to select an overlay explicitly. Otherwise the helper checks `AGENT_ORCHESTRATION_HARNESS`, a Codex thread marker (selects `codex`), then a T3 capabilities JSON supplied through `--available @file` (selects `t3`). Without a signal, global settings apply. Set separate IDs explicitly when environments using the same automatic ID need different overlays.

## Shared pools and scoped settings

- **Aliases**. Keep one canonical `providers[].id` per account. A list in `providers[].aliases` applies globally. A map from harness ID to one alias or a list applies in the named harness. An ID can identify only one pool within a harness. Use the discovery spelling for dispatch. Quotas and approvals use the canonical pool. Use block-list pool entries beginning with an unquoted `id` so quota updates can preserve the rest of the file.
- **Exposed pools**. `harnesses.<id>.providers` maps canonical pool IDs to options. An omitted map accepts all discovered offers. An empty map accepts none. A present map intersects its pool IDs with discovery and can override `service_tier` (default `default`) and `effort_key` (default from the pool or harness backend).
- **Preferences**. `harnesses.<id>.preferences` overlays base preferences by key, including nested keys. Keep shared approvals in base preferences. `routines.tick.interval_minutes` sets the existing tick cadence (default 30 minutes). The same key in scoped `preferences.tick` takes precedence, followed by the repo's `Tick.interval_minutes` override.
- **Adapter**. `harnesses.<id>.adapters.snapshot` supplies the default snapshot source (unset by default). An explicit `snapshot --from` wins. Use an adapter available in the installed skill.

Run `orch.py check` after a change. It detects aliases pointing at multiple pools and warns about providers with identical probe configuration.

## Review requirement

Highest to lowest precedence for `cross_family_high_risk`:

1. Repo `Review-options.by_harness.<id>.cross_family_high_risk`.
2. Local `harnesses.<id>.preferences.review.cross_family_high_risk`.
3. Repo `Review-options.cross_family_high_risk`.
4. Base `preferences.review.cross_family_high_risk` (default `false`).

A global `true` requires independent evidence on high-risk changes. It requires a different family where discovery exposes one. With only the author's family exposed, a fresh-context same-family receipt can satisfy the gate. A scoped `true` expressly requires a different family in that harness. Pass current discovery to `land-check` so it can apply this rule.

Use the `select --role reviewer` action to pick the reviewer and `review-round` to record the evidence. Retain the same discovery input for `report` and `board`. The board view masks catalog model and family labels outside that input in descriptive item cells.

*Done when*: the chosen harness and discovery are supplied, the account mapping passes `check`, and the review gate returns the applicable requirement.
