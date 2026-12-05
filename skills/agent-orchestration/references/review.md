# Reviewer and review gate

Use this file at review start and for every re-review.

## Generate the brief

Run `orch.py review-brief --ref ITEM --pr N --implementer MODEL --available DISCOVERY --complexity TIER --risk LEVEL` from the target checkout and follow the printed fetch command if commits are missing. Use the complexity and risk from `classify` and the same ledger item across rounds. Add `--focus TEXT` for judgment calls. Omit `--pr` and pass `--base REF` for a checkout-only review. Use `--adapter PATH` for a trusted executable implementing the [forge read protocol](repo-policy.md#landing-adapter).

*Done when*: the selected reviewer receives the exact range, any stored findings summaries or evidence links, and the recording command.

## Reviewer selection

- Run `scripts/orch.py probe` before generating the brief and follow the reviewer selection `action:` line. Start the first review in a fresh context using the [delegation surface](harnesses.md#delegation-surface). Capability comes before independence.
- Record `same-family` or `cross-family` in the receipt. A same-family selection may still fail the [scoped harness requirement](harness-settings.md#review-requirement) at landing.
- **High-risk reviewer (`stage` and `proceed`)**: on `high` risk, the review takes a reviewer meeting the reviewer tier when available. Follow the selection action when it calls for a quota hold or a degraded review.
- **From `select` only**: when Python is available, every reviewer, including a mid-review quota replacement, comes from a `select` `action:` line. For a quota stop, use [quota recovery](harnesses.md#quota-recovery-switch-in-place-new-child-or-scheduled-resume) with reviewer selection arguments. Pass `--paths` from the brief for `Review-skip` policy. For a refusal, follow the [failure action](supervision.md#failure-mode-retries).

## Re-reviews and evidence packs
- **Re-reviews**: run `land-check` and follow its `action:` line. Regenerate the brief for the current head and continue with the same reviewer when possible.
- **Shared evidence pack**: capture the merge base and head as full commit IDs before dispatch. For a large diff, have a cheap model assemble one `path:line` pack with the range, diff, and verification results. Give each reviewer only the same pack and raw diff for its independent first pass.
- **Round decision**: run `scripts/orch.py review-round --ref <item> --run-id <turn> --result <result> --base <SHA> --head <SHA> --evidence <result-label-or-URL>` and follow its `action:` line. Use a distinct `--run-id` per turn and full commit SHAs. Add `--delta-from <prior head>` for a delta on the same base. Repeat `--evidence` for multiple results, using labels or stable HTTP(S) URLs free of credentials, queries, and fragments. For a new findings, regression, or design-gap round, pass `--findings-file FILE` or `--report URL`. In the UTF-8 summary, include path:line and the failure or fix to verify. The tool reads the first 4 KiB, strips non-printing characters, and rejects credential-like text and HTTP(S) URLs with credentials, queries, or fragments. Use a credential-free report link. Use `--repo-dir DIR` for the reviewed checkout. The tool detects tracked changes when that checkout is at `--head`. Use `--dirty` when evidence includes untracked files or tracked changes from another checkout.
- **At the cap**: include a concrete reproduction for every `regression-vs-base`, `security`, or `data-loss` classification. On `stop-and-redesign`, report the evidence and cut scope, open a redesign issue, or ask the owner.
- **Resolve parallel findings**: on a clean follow-up, repeat `--resolves <run-id>` for each earlier run whose findings this review verified as resolved on the same or an equivalent patch.
- **Results**: use `regression` when the last fix introduced the finding and `design-gap` when the fix requires a design change outside the diff.
- **Non-blocking findings**: use `follow-up` when existing code or code a developer would normally write can trigger the finding. Use `accepted-risk` for contrived inputs, unused variants, or narrower theoretical edges of a fixed case.
- **PR disposition**: follow the `action:` line and record the result using the PR template.
- **Implementer passes**: run `review-round --self --ref <item> --run-id <pass-id>` after each self-review and follow its `action:` line. Use a distinct ID per pass. `preferences.review.max_self_passes` defaults to `2` (`0` skips self-review). Projects can override the caps and classes with `Review-options`.
- **PR text**: run `review-round --ref <item> --text-only` for PR-body edits after the initial review. Check the text diff and record the result. For a new commit, use the re-review scope above.

*Done when*: the independent review round records the examined range and evidence, and its `action:` has been applied.

## Review receipts

Record the actual author with `scope --base REF --ref ITEM --author P:M@E --author-role ROLE` and reviewer with `review-round --reviewer P:M@E --implementer MODEL`. Pass discovery to the [landing adapter](repo-policy.md#landing-adapter).

Classify judgment-based risk with repo policy. Apply the [harness requirement](harness-settings.md#review-requirement) and follow the landing decision.

When `allow_authorized_exception` is enabled, only the owner records an entry in `preferences.review.authorized_exceptions`, after approval through the repo’s exception process. Record the canonical `repo`, item `ref`, full `base` and `head` SHAs, and `approval` link for that range.

*Done when*: the landing decision shows a qualifying review, an approved exception or a hold with the required recovery step. Record the reviewer relation as evidence.

## Review attestation

When a review signal is configured, add `--reviewer <P:M@E> --implementer <model> --report <link>` to the round. Log both attempts with their verified `--effective` selections. The reviewer run posts the signal. `Review-attest: orchestrator-with-run-id` allows the orchestrator to relay that run and report if the reviewer cannot post.

Pass live signal evidence as `--attestation FILE` through the [landing process](repo-policy.md#landing-adapter) and follow its `action:` line.

*Done when*: `land-check` accepts both effective attempts and the current review with a clean or non-blocking decision, or landing is held.
