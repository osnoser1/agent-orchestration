# Reviewer and review gate

Reach this file at the reviewer step and for every re-review. Filters and ranking stay in `references/selection.md`.

## Reviewer selection
- **Tier**: equal to the implementer's tier; `high` risk bumps the reviewer one tier up (capped at T4).
- **Chosen at step start** (`SKILL.md` Step 3): run `scripts/orch.py probe`, then `select --role reviewer --implementer <model-id>` (bare `--implementer` also selects a reviewer) so the reviewer is ranked against the model that actually implemented.
- **Fallback order**. Capability comes before independence. Start the first review in a fresh-context subagent or new conversation using the dispatch surface in `references/harnesses.md`. Select from discovery in this order:
  1. Different family meeting the reviewer tier.
  2. Same family, different model, meeting the reviewer tier.
  3. Same model meeting the reviewer tier in a fresh conversation. Use a higher eligible effort when available.
  4. Different family below the tier, best available score.
  5. Same family below the tier, best available score.
- **Relationship**. Record `same-family` or `cross-family` in the review receipt. A single-family harness treats an independent same-family review as complete. Follow the selection action for any quota hold. Pending review follow-ups appear only where discovery can satisfy them.
- **High-risk reviewer (`stage` and `proceed`)**: on `high` risk, the review takes a reviewer meeting the reviewer tier (`rt`: fallback steps 1 through 3) under `stage` and for provisional `proceed` work (implementer below the required tier, `references/fallbacks.md`). When none is usable but an `rt` model waits on quota renewal, `select` records a `resume` follow-up for `rt` and exits `4`. With no `rt` model waiting, the full fallback order applies.
- **From `select` only**: when Python is available, every reviewer, including a mid-review quota replacement, comes from a `select` `action:` line. When `select` answers `fix …`, correct that argument as the line says and rerun `select`. Pass `--role reviewer --implementer <model-id>` with the selection arguments to `scripts/orch.py exhaust` on a mid-review quota error so the script returns the next reviewer directly.
- **Mid-review quota exhaustion**: reviewer children follow the same switch-in-place, new-child, scheduled-resume order as implementers (`references/harnesses.md`).
- **Exclusions**: exhausted, emergency, pay-per-use, `policy: avoid`, and unrated models stay out at every step (`SKILL.md` Step 7 gates). Pass `--paths` from the brief for `Review-skip` policy. For a provider refusal, follow [the failure action](supervision.md#failure-mode-retries).
- **Reviewer output**. Follow the selection action when no usable model remains. Exit `4` records a `resume` follow-up for quota recovery.

## Re-reviews and evidence packs
- **Re-reviews**: after fixes, run [the review gate](verification.md#final-check-before-landing-step-54) for the current range. Follow its `action:` line for the diff or range comparison. If the review was logged under a different name, pass `--repo-name NAME` to the gate. Continue the independent reviewer's context when the harness and pool allow it. Otherwise give a fresh reviewer the diff and prior findings.
- **Shared evidence pack**: capture the merge base and head as full commit IDs before dispatch. For a large diff, have a cheap model assemble one `path:line` pack with the range, diff, and verification results. Give each reviewer only the same pack and raw diff for its independent first pass.
- **Round decision**: run `scripts/orch.py review-round --ref <item> --run-id <turn> --result <result> --base <SHA> --head <SHA> --evidence <result-label-or-URL>` and follow its `action:` line. Use a distinct `--run-id` per turn and full commit SHAs. Add `--delta-from <prior head>` for a delta on the same base. Repeat `--evidence` for multiple results, using labels or stable HTTP(S) URLs free of credentials, queries, and fragments. A linked attestation report can also supply evidence. Use `--repo-dir DIR` for the reviewed checkout. The tool detects tracked changes when that checkout is at `--head`. Use `--dirty` when evidence includes untracked files or tracked changes from another checkout.
- **Resolve parallel findings**: on a clean follow-up, repeat `--resolves <run-id>` for each earlier run whose findings this review verified as resolved on the same or an equivalent patch.
- **Results**: use `regression` when the last fix introduced the finding and `design-gap` when the fix requires a design change outside the diff. Defaults are `preferences.review.max_rounds: 3` and `preferences.review.stop_on_regression: true`.
- **At the cap**: a `design-gap` or a `regression` with `stop_on_regression` enabled still stops review. Pass `--finding-class CLASS` per finding or `CLASS=COUNT` for a group. Use `regression-vs-base`, `security`, or `data-loss` with a concrete reproduction in the report. `preferences.review.after_cap_blocking` defaults to those classes. On `stop-and-redesign`, report the evidence and reduce scope, file a redesign, or ask the owner.
- **Non-blocking findings**: use `follow-up` when existing code or code a developer would normally write can trigger the finding. Use `accepted-risk` for contrived inputs, unused variants, or narrower theoretical edges of a fixed case.
- **PR disposition**: follow the counts in `action:`. Link the issues and record one line per accepted finding with its rationale under `## Accepted risk`. Then run the normal landing checks. `preferences.review.after_cap_nonblocking` defaults to `[follow-up, accepted-risk]`. Set it to `[follow-up]` to require an issue for every non-blocking finding.
- **Implementer passes**: run `review-round --self --ref <item> --run-id <pass-id>` after each self-review and follow its `action:` line. Use a distinct ID per pass. `preferences.review.max_self_passes` defaults to `2` (`0` skips self-review). Projects can override the caps and classes with `Review-options`.
- **PR text**: run `review-round --ref <item> --text-only` for PR-body edits after the initial review. Check the text diff and record the result. For a new commit, use the re-review scope above.

*Done when*: the independent review round records the examined range and evidence, and its `action:` has been applied.

## Review receipts

With `preferences.review.cross_family_high_risk` (default `false`, repo `Review-options` override), run `scope --base REF --ref ITEM --author P:M@E --author-role ROLE` at the committed head. Use the actual author's harness settings, including when a coordinator authored the patch. Use the same item in `review-round` and pass `--reviewer P:M@E --implementer MODEL` using the verified settings. Record the prior head with `--delta-from` for delta review. Pass current `--available` to `review-round` and `land-check` for the range before enqueuing.

Classify judgment-based risk with the repo policy. The helper also matches changed paths against `High risk` globs and flags edits to the listed `source:` files. A required review must cover the full patch through a full review, an equivalent patch, or a qualifying chain of reviewed deltas. Use [harness settings](harness-settings.md#review-requirement) to scope the family requirement. Follow the hold action when the current evidence is insufficient.

For a repo with an existing review exception process, `allow_authorized_exception` (default `false` in `preferences.review` or repo `Review-options`) lets the owner record its approved `{repo, ref, base, head, approval}` under `preferences.review.authorized_exceptions` (default `[]`). Use the canonical repo and item, full SHAs, and approval link. Apply the repo's approval process before recording this entry. Forge attestation and findings gates still apply.

*Done when*: the landing decision shows a qualifying review, an approved exception or a hold with the required recovery step. Record the reviewer relation as evidence.

## Review attestation

When a review signal is configured, add `--reviewer <P:M@E> --implementer <model> --report <link>` to the round. Log both attempts with their verified `--effective` selections. The reviewer run posts the signal. `Review-attest: orchestrator-with-run-id` allows the orchestrator to relay that run and report if the reviewer cannot post.

A configured review signal requires an attestation for the exact current head, even when `land-check` finds equivalent patch evidence. Read the forge signal and verify its author against the harness. Pass JSON fields `signal`, `run_id`, `provider`, `model`, `head`, and `posted_by` (`reviewer` or `orchestrator`) to `land-check --attestation <file>`. Include `author_run_id` for reviewer posts and `report` for relays.

*Done when*: `land-check` accepts both effective attempts and the current review with a clean or non-blocking decision, or landing is held.
