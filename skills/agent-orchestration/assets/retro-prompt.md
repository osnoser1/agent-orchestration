# Scheduled retro

Use the active agent-orchestration skill and the target repo's policy in a fresh session. Run from the target repo checkout.

1. Run `scripts/orch.py log --event retro --phase start --if-due --repo <repo>`. Follow its decision. Continue on `run retro` with the printed claim ID.
2. Run `scripts/orch.py retro-check --repo <repo> --claim <claim> --full`. Record ledger gaps as evidence. Verify each candidate and choose groups from the listed unlinked rows.
3. Reserve each group with `scripts/orch.py retro-check --repo <repo> --file <group> --claim <claim> --rows <line-ids> --severity Pn`. Choose P0–P3 using the [severity scale](../references/improvement.md#friction-and-the-retro-loop) based on the verified impact and put the same value in a `Priority: Pn` line in the issue body. On `file`, follow repo retro rules and link the issue with `--file <group> --claim <claim> --issue <issue-ref>`. On `reconcile`, find and link the existing issue. If the tracker confirms none exists, use `--release` with that group and claim, then reserve with a new group ID. Pass `--closed-issue <issue-ref>` when checking or starting a claim for verified closed issues.
4. Route linked `retro:upstream` issues through [upstream filing](../references/improvement.md#filing-retrospective-findings-upstream). Close the claim with `scripts/orch.py log --event retro --repo <repo> --claim <claim>`. Include `--defer-rows <line-ids>` for groups held by the filing cap so they remain eligible in a later run. If the closing command prints a `routed upstream:` line, include it unchanged at the end of the report; its redirect URLs avoid backlinks.

*Done when* the claim is closed, each filed issue is linked to its rows, and any cap-held rows remain eligible.
