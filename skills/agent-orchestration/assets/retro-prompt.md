# Scheduled retro

Use the active agent-orchestration skill and the target repo's policy in a fresh session. Run from the target repo checkout. Replace `<repo>` with its canonical ledger name.

1. Run `scripts/orch.py log --event retro --phase start --if-due --repo <repo>`. Follow its decision. Continue on `run retro` with the printed claim ID.
2. Run `scripts/orch.py retro-check --repo <repo> --claim <claim> --full`. Backfill any reported ledger gaps. Verify each candidate against the repo's evidence and choose groups from the listed unlinked rows.
3. Before filing a group, run `scripts/orch.py retro-check --repo <repo> --file <group> --claim <claim> --rows <line-ids>`. Use one stable group ID. On `file`, use the repo's retro rules and link the actual issue with `retro-check --repo <repo> --file <group> --claim <claim> --issue <issue-ref>`. On `reconcile`, look for its existing issue before deciding whether to use the reservation. Pass `--closed-issue <issue-ref>` only for verified closed issues.
4. Close the claim with `scripts/orch.py log --event retro --repo <repo> --claim <claim>`. Include `--defer-rows <line-ids>` for groups held by the filing cap so they remain eligible in a later run.

*Done when* the claim is closed, each filed issue is linked to its rows, and any cap-held rows remain eligible.
