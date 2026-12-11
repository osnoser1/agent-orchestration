# Harness settings

Use current discovery and `orch.py --harness <id> <command>` when selecting an overlay explicitly. Set separate IDs when environments with the same automatic ID need different settings.

## Shared pools and scoped settings

- **Aliases**. Keep one canonical `providers[].id` per account. A list in `providers[].aliases` applies globally. A map from harness ID to one alias or a list applies in the named harness. An ID can identify only one pool within a harness. Use the discovery spelling for dispatch. Quotas and approvals use the canonical pool. Without a harness signal, the helper resolves base IDs and global aliases first, then a scoped alias if it identifies one pool across all scopes. Pass `--harness` when the alias identifies different pools in different scopes. Use block-list pool entries beginning with an unquoted `id` so quota updates can preserve the rest of the file.
- **Preferences**. Put scoped settings under `harnesses.<id>.preferences` and keep shared approvals in base preferences. See [the supervision loop](supervision.md#supervision-loop) for tick cadence.
- **Dispatch adapter**. Set `harnesses.<id>.adapters.dispatch` to `t3`, `claude`, `codex`, or `normalized`. The three named harnesses default to their own adapter. Other harnesses default to `normalized`, which accepts the reported `provider`, `model`, `effort`, `service_tier`, and optional `executed_model` keys.

## Review requirement

A global `true` requires independent evidence on high-risk changes. A fresh-context review can use any model, including the implementer's; the implementer's own runs, including runs under alternate repo names, do not qualify. `select --role reviewer` prefers a different family. A repo policy `true` requires a different family when discovery exposes one and accepts a same-family review when only the author's family is exposed. A scoped `true` requires a different family in its scope. Pass current discovery to `land-check` so it can apply this rule.

Use the `select --role reviewer` action to pick the reviewer and `review-round` to record the evidence. Retain the same discovery input for `report` and `board`.

*Done when*: the chosen harness and discovery are supplied, the account mapping passes `check`, and the review gate returns the applicable requirement.
