# Reviewer and review gate

Use this file at review start and for every re-review.

For work requiring review before merge, set `PUBLISH_MODE` to `draft+hold` or `ready+hold`, including when repo policy selects `queue-on-publish`. A hold is the repository mechanism that keeps a ready PR out of the landing queue. Remove it only after the independent review and its landing decision; for `draft+hold`, mark the PR ready first, then remove the hold.

## Reviewer selection

- Run `scripts/orch.py probe` at review start, then `orch.py select --role reviewer --implementer MODEL --ref ITEM` and follow its `action:` line. Use the canonical forge item once it exists. Start the first review in a fresh context using the [delegation surface](harnesses.md#delegation-surface). Capability comes before independence. Prefer a cross-family reviewer among capable choices.
- Record `same-family` or `cross-family` in the receipt. A same-family selection may still fail a [repo or scoped review requirement](harness-settings.md#review-requirement) at landing.
- **High-risk reviewer (`stage` and `proceed`)**: on `high` risk, the review takes a reviewer meeting the reviewer tier when available. Follow the selection action when it calls for a quota hold or a degraded review.
- **From `select` only**: when Python is available, every reviewer, including a mid-review quota replacement, comes from a `select` `action:` line. For a quota stop, use [quota recovery](harnesses.md#quota-recovery-switch-in-place-new-child-or-scheduled-resume) with reviewer selection arguments. Pass `--paths` from the brief for `Review-skip` policy. For a refusal, follow the [failure action](supervision.md#failure-mode-retries).

## Re-reviews and evidence packs
- **Re-reviews**: run `land-check` and follow its `action:` line. Send deltas to the same reviewer thread when the harness permits. Otherwise, give a fresh reviewer the delta and prior findings.
- **REVIEWER ONLY**: fill the [brief's reviewer fields](brief-template.md) with `review-round --brief --ref ITEM --repo-dir DIR --head SHA`. For a canonical GitHub PR, it prints passed checks only when the PR head equals SHA. For other forges, use the forge's checks for that exact commit. If none can be verified, list none. Set `preferences.review.reviewer_runs_ci_suites` to `true` to rerun CI-covered suites (default `false`). The repo's `Review-options.reviewer_runs_ci_suites` overrides it. Apply the brief's focused verification, complete first pass, and delta classification.
- **Range-diff**: when `land-check` asks for a range-diff, give the reviewer both ranges and the prior review. The reviewer examines every changed (`!`) commit. New-side (`>`) commits never count as range-diff evidence; review them with a delta (`--delta-from`) or a full-range review. Use the printed `review-round` command with the reviewer's actual run, identity, result, and evidence. Record `findings` when the range-diff reveals non-mechanical changes.
- **Before the cap**, follow `land-check` for merge updates. Automatic merges can carry a clean review with `Review-options.chain_automatic_merges` (default `true`, Git 2.38+). For `--merge-from`, review the resolution with `git show --remerge-diff` (Git 2.36+), including submodule changes. Review the full range through the current head when fixes follow a merge or a rebase drops a reviewed resolution.
- **Shared evidence pack**: capture the merge base and reviewed head as full object IDs before dispatch. For a large diff, have a cheap model assemble one `path:line` pack with the range, diff, and verification results. Give each reviewer only the same pack and raw diff for its independent first pass.
- **Staged candidate**. In the checkout that will create the commit, save `TREE=$(git write-tree)`. Use the merge base with the fetched target as `BASE` in `review-round --brief --ref ITEM --repo-dir DIR --base BASE --head "$TREE"`. Run the printed diff command and review the full range, including earlier branch changes. For a clean review without findings, record the same base and tree in that checkout before committing. Follow the printed command to commit and check landing. For findings or partial reviews, record the reviewed commit instead. Verify forge CI on the commit.
- **Record each round**: run `review-round --ref ITEM --run-id RUN --base SHA --head SHA --evidence LABEL --result RESULT` and follow its `action:` line. Supply full SHAs, distinct run IDs, and any repeated evidence labels or stable URLs. Use `--repo-dir DIR` for the reviewed checkout and `--dirty` if untracked files or another checkout's changes were reviewed. The ledger records the checkout HEAD as `checkout_head` when available.
- **Import a report**: use `--from-report FILE` in place of `--result` and `--finding-class`. Start a line with `VERDICT: clean|findings|regression|design-gap`, choosing one lowercase value. Add `FINDINGS: CLASS=COUNT ...` for `findings`; for `clean`, omit it or use only `follow-up` and `accepted-risk`. Use classes from `review-round --help`.
- **Resolve verified findings**. Add `--delta-from PRIOR_HEAD` to record a delta on the same base. Repeat `--resolves FINDING_RUN` for each fix verified by an independent review of the same range, equivalent patch, or recorded delta chain. Use a clean review for unclassified findings, redesigns, `regression` or `design-gap` results, and the `regression-vs-base`, `security`, or `data-loss` classes.
- **Amend resolutions**. If an existing clean or non-blocking round verified fixes for earlier runs, call `review-round --ref ITEM --repo-dir DIR --run-id REVIEW --resolves FINDING_RUN`. The command reuses the recorded result and evidence and appends the added IDs to the ledger. For a finding recorded after that round, obtain a later independent review and record the resolution with its run ID.
- **At the cap**: follow the printed `review-round --cap` command. Pass the current PR range if requested. For a final review, send the printed brief and bind the reviewer run with the printed `dispatch-check` command. Record the result for the pinned range and follow its disposition.
- **After the cap**, run `land-check` whenever the head moves. A changed PR patch or a new head on the same base requires `--close-and-redesign`. If a target merge or rebase preserves the patch, have the selected reviewer examine the full range in a fresh context, including every conflict resolution. Save the observation and report under the printed filenames. Follow `review-round --selection` to redesign for a non-clean verdict or check landing for a clean one. This review uses no fix round.
- **Priority**: classify findings with the [severity scale](improvement.md#friction-and-the-retro-loop).
- **Results**: use `regression` when the last fix introduced the finding and `design-gap` when the fix requires a design change outside the diff.
- **Non-blocking findings**: use `follow-up` when existing code or code a developer would normally write can trigger the finding. Use `accepted-risk` for contrived inputs, unused variants, or narrower theoretical edges of a fixed case. File the issues or record the `Accepted risk` lines named by `review-round` without patching the branch for those findings, then run the printed `land-check` command. Treat wording or style in a release-note fragment as `follow-up` when the statement is factually correct. To keep the pre-cap hold, set `preferences.review.block_followups_before_cap` or the repo's `Review-options.block_followups_before_cap` to `true` (default `false`).
- **Supersession**: `land-check` can supersede earlier predecessor findings with a later clean full review that covers the range, including through successive range-diffs. For coverage carried through an intermediate range, record the actual reviewer identity. Before the cap, supersession alone allows any model. The landing policy still applies. Fresh context is evidenced by a distinct `review-round` run ID. For supersession, `land-check` ignores full review runs that the ledger attributes to the implementer for that item, including reviews with non-blocking follow-ups. The ledger cannot detect other conversation reuse. A full review with findings can supersede earlier findings at or after the round cap when it identifies the reviewer and records only follow-ups that pass the configured review policy. For an intermediate full review to supersede inherited findings, every commit in the finding range must appear unchanged in that review range; finding ranges with merge commits stay held. A full review of the current range or its equivalent patch can supersede without that commit check.
- **PR disposition**: follow the `action:` line and record the result using the PR template.
- **Implementer passes**: run `review-round --self --ref <item> --run-id <pass-id>` after each self-review and follow its `action:` line. Use a distinct ID per pass. `preferences.review.max_self_passes` defaults to `2` (`0` skips self-review). Projects can override the caps and classes with `Review-options`.
- **Blocking fixes**: if you patch a small blocking finding yourself, run the brief's full `VERIFICATION` and obtain and record the independent delta review.
- **Text-only edits**: run `review-round --ref ITEM --text-only` for PR-body edits after the initial review. For committed edits, add `--repo-dir DIR --base BASE --head HEAD --delta-from PRIOR_HEAD`. The command checks the committed delta against `Review-options.text_only_paths`, a list of repo-relative files or directories. Use a trailing slash for a directory. The default is the directory in `Review-options.changelog_fragment_dir`, or an empty list when that key is absent. The allowance covers additions and body edits. Fragment front-matter changes require a normal delta review. On acceptance, verify factual accuracy in the diff and record the result in the PR. On rejection, follow the printed command for a normal delta review. `land-check` can carry existing code-review evidence across deltas within the allowance.

*Done when*: the independent review records the examined range and evidence, or the PR records the accepted text diff check. Apply the final `action:` line.

## Review receipts

Record the actual author with `scope --base REF --ref ITEM --author P:M@E --author-role ROLE` and reviewer with `review-round --reviewer P:M@E --implementer MODEL`. Pass discovery to the [landing adapter](repo-policy.md#landing-adapter).

Classify judgment-based risk with repo policy. Apply the [harness requirement](harness-settings.md#review-requirement) and follow the landing decision.

When `allow_authorized_exception` is enabled, only the owner records an entry in `preferences.review.authorized_exceptions`, after approval through the repo’s exception process. Record the canonical `repo`, item `ref`, full `base` and `head` SHAs, and `approval` link for that range.

*Done when*: the landing decision shows a qualifying review, an approved exception or a hold with the required recovery step. Record the reviewer relation as evidence.

## Review attestation

When a review signal is configured, add `--reviewer <P:M@E> --implementer <model> --report <link>` to the round. Remove credentials and query strings from new report links; fragments are allowed. Log both attempts with their verified `--effective` selections. The reviewer run posts the signal. `Review-attest: orchestrator-with-run-id` allows the orchestrator to relay that run and report if the reviewer cannot post.

Pass live signal evidence as `--attestation FILE` through the [landing process](repo-policy.md#landing-adapter) and follow its `action:` line.

*Done when*: `land-check` accepts both effective attempts and the current review with a clean or non-blocking decision, or landing is held.

## Review-chain planner

After a rebase or target merge, run `land-check --plan` with the landing arguments to get the next review commands. Use the same ref for `review-round` and `land-check`. Review each printed range before recording its result.

To include the plan on review-evidence holds, set `preferences.review.chain_plan: advisory` in assets (default `off`).

*Done when*: `land-check` returns the decision for the reviewed head.
