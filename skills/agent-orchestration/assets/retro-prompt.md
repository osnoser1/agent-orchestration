# Scheduled retro

Use the active agent-orchestration skill and the target repo's policy in a fresh session. Run from the target repo checkout.

1. Run `scripts/orch.py log --event retro --phase start --if-due --repo <repo>`. Follow its decision. Continue on `run retro` with the printed claim ID.
2. Run `scripts/orch.py retro-check --repo <repo> --claim <claim> --full`. Record ledger gaps as evidence. Verify each candidate and choose groups from the listed unlinked rows.
3. Reserve each group with `scripts/orch.py retro-check --repo <repo> --file <group> --claim <claim> --rows <line-ids> --severity Pn`. Choose P0–P3 using the [severity scale](../references/improvement.md#friction-and-the-retro-loop) based on the verified impact and put the same value in a `Priority: Pn` line in the issue body. On `file`, add an evidence comment to an open issue that covers the group or file an issue under the repo's retro rules. Link that issue with `--file <group> --claim <claim> --issue <issue-ref>`. On `reconcile`, find and link the existing issue. If the tracker confirms none exists, use `--release` with that group and claim, then reserve with a new group ID. Pass `--closed-issue <issue-ref>` when checking or starting a claim for verified closed issues.
4. Route linked `retro:upstream` issues through [upstream filing](../references/improvement.md#filing-retrospective-findings-upstream). Close the claim with `scripts/orch.py log --event retro --repo <repo> --claim <claim>`. Pass `--defer-rows <line-ids>` for unresolved groups that need a later retro. If the closing command prints a `routed upstream:` line, include it unchanged at the end of the report; its redirect URLs avoid backlinks.

*Done when* the claim is closed, every recorded group has an issue linked to its rows, and deferred rows remain eligible.
