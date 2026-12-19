# Harness settings

Use current discovery and `orch.py --harness <id> <command>` when selecting an overlay explicitly. Set separate IDs when environments with the same automatic ID need different settings.

## Shared pools and scoped settings

- **Aliases**. Keep one canonical `providers[].id` per account. A list in `providers[].aliases` applies globally. A map from harness ID to one alias or a list applies in the named harness. An ID can identify only one pool within a harness. Use the discovery spelling for dispatch. Quotas and approvals use the canonical pool. Without a harness signal, the helper resolves base IDs and global aliases first, then a scoped alias if it identifies one pool across all scopes. Pass `--harness` when the alias identifies different pools in different scopes. Use block-list pool entries beginning with an unquoted `id` so quota updates can preserve the rest of the file.
- **Preferences**. Put scoped settings under `harnesses.<id>.preferences` and keep shared approvals in base preferences. See [the supervision loop](supervision.md#supervision-loop) for tick cadence.
- **Dispatch adapter**. Set `harnesses.<id>.adapters.dispatch` to `t3`, `claude`, `codex`, or `normalized`. The three named harnesses default to their own adapter. Other harnesses default to `normalized`, which accepts the reported `provider`, `model`, `effort`, `service_tier`, and optional `executed_model` keys.

## Review requirement

`cross_family_high_risk` accepts `false`, `true`, or `"strict"`. A global `true` requires fresh-context review evidence on high-risk changes; a fresh-context review from the author's family or model satisfies the gate, while implementer runs (including under alternate repo names) and spoofed aliases stay excluded. `select --role reviewer` applies the [reviewer preference order](review.md#reviewer-selection). A repo policy `true` requires a different family when another family is available now (exposed and usable per `probe`) and accepts a same-family fresh-context review otherwise. `"strict"` (global or repo policy) holds whenever discovery exposes another family, even if exhausted. A scoped `true` or `"strict"` requires a different family in its scope. Pass current discovery to `land-check` so it can apply this rule.

Use the `select --role reviewer` action to pick the reviewer and `review-round` to record the evidence. Retain the same discovery input for `report` and `board`.

*Done when*: the chosen harness and discovery are supplied, the account mapping passes `check`, and the review gate returns the applicable requirement.
