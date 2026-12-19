# Orchestrator changelog

## 0.111.0

- Fall back in `select --role reviewer`, `defer --role reviewer`, and `launch` across different family available now -> different model of the author's family -> author's model in a fresh context (never an implementer run), holding only when no candidate across those steps meets the reviewer tier.
- Replace "degraded" labels on valid tier-meeting same-family fresh-context reviews with `same-family` (`same-model, fresh context` when the author's model reviews in a fresh context) and stop queueing blocking `preferred-review` follow-ups for them.
- Key `cross_family_high_risk: true` on families available now (exposed and usable per `probe`), and add `cross_family_high_risk: "strict"` across `assets.yaml`, harness overlays, and `Review-options` to hold whenever another family is exposed even if exhausted.
- Accept fresh-context same-model reviews in `review-round` and `land-check` while keeping self-review (implementer runs and spoofed aliases) strictly excluded.

## 0.110.1

- `repo.py release --publish` now replaces a release PR in the same pass when a required check failed and the default branch has moved past the PR's base (it closes the PR, then reopens on the same cut or recuts), and opens the replacement for a closed release PR without a second rerun. A failure that persists on the same base is left to the human.

## 0.110.0

- Child health no longer treats a peer coordinator as a child once its row in the coordinator's plan is done, and repeated cap closures now print "open or route to a redesign epic" as the board and tick advice. Document the peer-versus-child and architecture-before-patches rules in `references/supervision.md`, and the implementer workspace rule (harness-provided isolated checkout, no worktree creation in the brief) in `references/harnesses.md`.

## 0.109.0

- Add an orchestrator triage step to `references/review.md`: judge every reviewer finding before the fix brief, fix legitimate ones, and cut or downgrade far-fetched edge cases while reporting what was cut. State that minor follow-ups go to `followup_target` as comments, not issues, and that follow-ups only a closed PR motivated are closed or retargeted.

## 0.108.0

- Make `review-round` print one final review at `stop-and-redesign` before the cap, with no fix round first, instead of "report to the orchestrator". Mark the last fix round before the cap as blocking findings only, and document the redesign-after-the-cap steps in `references/review.md`.

## 0.107.0

- Let npm consumer manifests pack one launcher per alias, copy wrapper `exports` and extra files, and write `license` and `licenseFile` into every package. Manifests without these fields pack unchanged.

## 0.106.1

- Clarify upstream privacy, untrusted issue data, and authorization for persistent scheduling.

## 0.106.0

- Print the moved follow-up's new selector and exact completion command after rekeying it.
- Support multicall npm wrappers with an optional ESM fallback and per-repository release settings. Dry-run a tagged release against staged platform binaries.
- Add an optional evidence store for imported review reports, plan closures, and retrospective reports.
- Preserve validated npm publishers on renewal, verify placeholder deprecations, and check reserved packages with read-only `verify`.

## 0.105.0

- Use cached issue factors and backlog scores to advise priority updates and apply retro cap exemptions.
- Keep worktree eligibility summaries stable across branch-specific commands and exclude the invoking checkout from supervision advice.
- Skip unsafe summary files and retain candidates when removal fails.
- Changed: undeclared nonexistent retro dispatch paths hold; declare new paths with `--new-path`.
- Derive dispatch paths from a committed diff and classify all affected paths.
- Added: a dry-run slice runtime resolver for release exclusions and target availability.
- Fixed: mapped usage captures buffer observations in memory up to 16 MiB before spilling to a temporary file.

## 0.104.0

- Inspect linked worktrees and retire clean, idle checkouts when their history is verified.

## 0.103.1

- Read target policy only from `<remote>/<base_ref>` or the chosen remote's default branch (#991 amendment 8): review selection and rounds warn and keep the checkout policy without a fresh target, and land-check holds until the target is known and contains the review base.
- Never fail review selection or rounds on target facts (#991 clarification 11): a `--head` that is not a commit, a missing remote or an unreadable target policy keeps the checkout policy with a warning, and a diff the High risk rules cannot classify counts as high risk. land-check holds on those inputs with a command to run.
- Keep the checkout policy, without target promotion, when an explicit `--base` cannot be related to `--head` (an unresolved base, a shallow clone or a missing parent) or the target policy is invalid in any field.
- Make land-check's printed retries safe to run: a `--head` that is not a commit is resolved into `REVIEW_HEAD` by a separate step whose failure stops the retry, and a blob, a tree or an empty `--head` asks for the commit. An empty `--head` now holds instead of landing `HEAD`. When the chosen remote's name is not valid UTF-8 or the target's objects are missing, land-check holds with a `git remote rename` or `git fetch --refetch` command instead of failing.

## 0.103.0

- Route child orchestrator approval questions to its coordinator and provide a non-blocking default.
- Add global `preferences.daemon.durability: on` to sync keyed mutations on every transport before acknowledgement (default off, which keeps the direct worker path). With durability on, up to 128 keyed mutations share one sync per file within `preferences.daemon.group_commit_ms` (default 2, zero syncs each request alone).

## 0.102.2

- Fix `ledger-check --migrate` to make rewritten ledger segments durable before replacing them.

## 0.102.1

- Split ledger helpers and audit reports into smaller modules without changing behavior.

## 0.102.0

- Surface child orchestrator health in board and tick using plan references and ledger evidence.

## 0.101.1

- Require a counterexample test for each reviewer-prescribed rule in fix rounds, and an inventory of real input shapes before a format rule is chosen.

## 0.101.0

- Allow retro policies to use forge required checks for landing verification.

## 0.100.0

- Shadow comparisons distinguish issues from merge requests where numbering can overlap. Use an explicit item URL with correct-identity to bind a missing kind by row digest.
- Read committed daemon invalidations with `daemon.events` over UDS or loopback HTTP. Configure the in-memory history with `preferences.daemon.event_capacity` (default 4096).
- Retire HTTP discovery on SIGHUP, bound slow requests and return parse errors for invalid UTF-8 and leading byte order marks.

## 0.99.3

- Record the merge-base for committed review evidence when the proposed base is an advanced target tip.
- Accept a clean full-range review that verifies fixes after automatic target merges.

## 0.99.2

- Identity correction advice now checks flattened repository names. Checkout comparisons skip rows without commit evidence.

## 0.99.1

- Route classified blocking findings to a fix round before the review cap and prevent them from allowing landing at the cap or in a final review. Hold conflicting clean verdicts and unclassified blocking severity with a command to retry the corrected report.

## 0.99.0

- Review reports now count the pending round from the history read before the write. Admission decisions still use existing labels.

## 0.98.1

- Check forge admission before retrying an uncertain enqueue, redact secrets in adapter errors, and reject GitHub check rollups from a different commit.

## 0.98.0

- Serve local JSON-RPC over authenticated loopback HTTP with `daemon --foreground --http-port 0` or `preferences.daemon.http_port`. HTTP stays disabled by default.

## 0.97.4

- Land-check reports pending required checks, enqueue errors, and the reason a pull request is missing from the merge queue, with a command to retry.

## 0.97.3

- Forward each local RPC caller's environment and umask, run callers with another interpreter or startup locale locally, and refresh cached daemon settings and parsed assets after file changes.
- Require an explicit foreground daemon and stop cleanly on source replacement or exhausted file watches.

## 0.97.2

- Remove URL userinfo and the allowlisted token and signing query parameters from `--ref` before writing output or ledger rows. Forge item links lose their navigation query and fragment. Other URLs retain item identifiers such as Jira's `key`.
- An item already in review can restart its round count after upgrading if its historic ledger key included URL credentials or forge navigation data. Owner pauses continue to match those refs.

## 0.97.1

- Record the item kind of an unverified reference when the input states it, and verify host-qualified references from named projects. Shadow comparisons now flag ambiguous claims and recognize checkout-backed project renames.

## 0.97.0

- Record versioned change identities and report disagreements with existing review and landing matches. Admission decisions and retry commands stay unchanged.

## 0.96.0

- Compile structured worker receipts and verify their reported heads at handback.
- Archive lossless reports with hash-verified, byte-budgeted receipt queries.
- Recover receipt fields from terminal Codex rollouts and T3 run projections.

## 0.95.3

- Verify normalized T3 dispatch observations and show how to supply evidence for any missing settings.

## 0.95.2

- Preserve percent-encoded harness turn IDs, bind final review selections and attempts together, and reject a reviewer turn recorded again with other evidence under another spelling of the same PR. Identical evidence under another spelling, and one turn reviewing several PRs, still record.
- Keep conflicting legacy review results visible, reject changed evidence under an encoded alias, and replay unambiguous pre-upgrade final review bindings.
- Ask for the repository name before dispatch when selection cannot create a usable receipt from the checkout name.

## 0.95.1

- Preserve engine lint policies while upgrading Swarmready, check Oxlint configuration changes against the target branch, and use its CI recovery adapter.

## 0.95.0

- Compile complete worker briefs from `launch` and lint hand-written briefs.
- Record compiled brief digests and declared paths with selection receipts.

## 0.94.2

- Keep retro filing open when the fix dispatch cap is full and exempt P0/P1 dispatches by default.

## 0.94.1

- Refresh CI suite weights opportunistically in release pull requests when predicted shard load changes materially.

## 0.94.0

- Advise when a retro is due on landing and item completion.
- Direct review follow-ups to an existing topic or configured aggregate target by verifiable cause.
- Hold blocking findings open when a review cites an empty delta, and point to the merge resolution or a full review that can verify the fix.
- Protect engine lint rules from inline suppressions, reject internal index re-exports, and check for dead code and dependencies in CI.
- Add an opt-in local daemon for engine JSON-RPC calls with direct execution when the socket is unavailable.
- Preserve full pull request history when preparing native engine tests, and clarify index requirements and native build instructions.
- Let `review-round --merge-from` reuse a full review when a different author fixes the findings and an independent delta review resolves them under the configured review policy.
- Balance tests without recorded CI weights by placing them on the lightest shard using estimated CPU costs.

## 0.93.0

- Run `land-check --operation merge` with a live adapter to check review evidence and land in one call. It accepts equivalent PR refs and exact-range evidence for forge-linked issues, reports queue or merge status, and keeps the split receipt flow available.
- Apply the pre-cap follow-up policy to clean reviews and explain resolution rejection reasons.
- Require user confirmation with `review_distinct: true` for new plain local models to review within their family. Reject routed local entries and overlapping model IDs or aliases for same-family review, including during escalation.
- Validate queued releases against their original cut and carry later fragments into the next release.
- Enqueue, resume and publish release PRs with `repo.py release --publish` on branches with a GitHub merge queue.
- Align and limit local reviewer vouching advice, preserve bundled coordinator status, and reject routed display names for same-family confirmation.

## 0.92.4

- Exclude the implementer's model before counting gated reviewer offers, avoiding spending or threshold prompts that cannot unlock an independent review.

## 0.92.3

- Let an independent review resolve verified blocking findings with `--resolves` when only policy-permitted follow-ups or accepted risks remain.
- Have `land-check` suggest amending an eligible delta review when it verified fixes but omitted their run IDs.
- Keep the native ledger handoff gate active, defer SQLite loading, and document index settings.

## 0.92.2

- Add optional ledger point reads with a recoverable local index. Set AO_LEDGER_INDEX=0 to use the JSONL scanner. Writes continue to use the existing Python store.
- Count changes since the previous reviewed PR patch toward the review cap, including reverts and edits during rebases or merges. Set `preferences.review.round_counting` to `review` to count each review again.
- Accept a full review and a clean delta resolving its findings as merge evidence across a change of implementer.

## 0.92.1

- Keep emergency rungs out of automatic escalation. Show the required grant for an explicit switch and print a selection receipt for verifying the switched turn.

## 0.92.0

- Honor an explicit Python rollback or native opt-out in either assets or the environment. Report conflicts at the end of check, inherit settings for empty variables and verify the development runtime without starting Node.
- Add a private read-only review summary for hybrid engine comparisons. Keep all public commands and review decisions on their existing paths.
- Require a distinct reviewer model across aliases and fallback routes. Use another model in a fresh context when policy permits a same-family review.
- Opt into automatic high-risk classification for CI and hooks with `High risk: class:auto-activating`. Upgrade all installations before configuring the optional cross-family status verifier. Publication remains disabled.
- Restore standard spacing and move the assets diagnostics loader to the module header.
- Start Python directly from the TypeScript entry, preserve the environment, forward repeated cancellation signals and report dispatcher startup failures over JSON-RPC.
- Reject overflowing request IDs before executing single commands. Report runtime fallback and hook latency as notes so configuration checks can finish.

## 0.91.1

- Match vendor-qualified reviewer models to their catalog identities when validating a post-cap review.
- Verify an omitted T3 service tier for default selections when the observed provider has no tier option.

## 0.91.0

- Add a global per-model avoid list for selection, quota fallback, and dispatch verification. Report policy-only group overlaps and policy changes during quota probes.
- Run `ledger-check --repair` to repair archive names under both stream locks. Ledger checks now flag partially published data and explain how to handle missing archives.
- Allow a fresh full review after the review cap when upstream edits only change surrounding context. Recognize equivalent PR references and let reviewers selected without a pinned range record the range they reviewed.
- Reuse GitHub review evidence after an organization rename within the same ledger repository and PR number.

## 0.90.1

- Require one fresh full review when a target merge or rebase preserves the PR patch after the review cap. Route changed patches to redesign with the affected paths. Follow the printed commands to bind the reviewer and verify the updated head without spending a fix round.
- Review a merge and subsequent fixes together at the current head.

## 0.90.0

- Recognize runtime preferences in check and warn when the development engine is unavailable. All commands still run in Python. Upgrade every installation before adding runtime keys so older checks do not suggest removing a Python rollback pin.
- Resume mixed-version ledger repairs in order, verify pending copies against published rows, and keep backup files out of segment repairs.
- Route receipt-backed merges through the target branch's merge queue and check admission outcomes with `land-check --status`. Upgrade before setting `preferences.landing.merge_queue` or returning `merge_queue` from an adapter.
- On targets already declaring `Merge-queue: on`, regenerate old receipts and ensure the adapter supports `queue`. Even without new settings, `--operation merge` now sends `queue` to the adapter.
- After admission, repeating `--operation merge` with an executable adapter rechecks the receipt without writing. If only the target tip advanced, this now exits 0 instead of 3. Use `--status` for the outcome and enforce merge-time gates on the forge.
- Move the repository to `swarm-ax/agent-orchestration` and update hard-coded slugs.
- Migrate engine lint to `@swarm-ax/swarmready@0.2.1`, chosen for its SLSA v1 npm provenance, and update the Claude plugin owner and author to `swarm-ax`.

## 0.89.0

- Perf gate: when the base already sits at a command's absolute budget, fail only on a regression beyond the noise allowance, and print an advisory that the command is over budget, instead of failing every PR on jitter.
- Enable lossless segment retention with `preferences.ledger.retention_enabled` in split mode. Ledger checks consolidate archives after 90 days by default. Set `retention_days` to change the window or disable retention to stop consolidation.
- Split asset model resolution and preference diagnostics into focused modules.

## 0.88.0

- Hold landing when a later review reports blocking findings on a contained range until a resolving round or a newer full review covers them.
- Let a fresh full review verify an unchanged rebased patch after final review. Accept a dropped merge of the old base in range-diff reviews only when Git reproduces its tree without conflicts. Keep that full-review receipt in ledger summaries so a later rebase can range-diff from it, and do not count it as an extra implementation round.
- Stamp new ledger rows with a machine-local host identity and a unique idempotency key. Set `AO_HOST_ID` to override the generated host identity.
- Reject repeated ledger writes that use the same explicit idempotency key.
- Detect layout changes during usage ingestion without repeating preparation for decision-only rotations.
- Warn when a changed file approaches its configured line limit.
- Keep engine tooling TypeScript-first and check JavaScript exceptions and function limits.
- Warn when changed TypeScript files approach their line limits.
- Split review and landing implementation modules by responsibility without changing behavior.

## 0.87.0

- Preserve `--plan` when retrying an explicit landing base after fetching and offer a full review when the recorded base is still ahead.
- Let provider instances declare offered reasoning efforts for model selection and dispatch verification.
- Stream ledger reads during supervision so usage history no longer fills memory on each tick. Keep only relevant events for board, landing and capacity checks.
- Reuse a full clean review of staged changes for the next commit. Save the tree SHA with `git write-tree` before review, review that tree against the base, and pass its SHA to `review-round --head`. With a commit SHA the existing rules apply. `land-check` verifies the exact base, parent, tree and content before accepting the review.

## 0.86.0

- Declare and validate Python 3.10 as the minimum version for the optional orchestration helper.
- Warn when a merged-result check leaves observed descendants running after exit or timeout on POSIX.
- Accept explicit live review ranges with landing adapters and suggest the combined rebase and delta review when applicable.
- Hold local landing when an explicit review base falls outside the fetched default branch and print a retry that infers the base.
- Set `preferences.ledger.layout` to `split` to move new usage and quota samples to a separate stream. Switch back to `single` at any time. Both modes read the full history.
- Rotate decision and usage segments before the next write at 2 MiB and 32 MiB respectively. All harnesses share storage settings. Writers repair incomplete order markers under both locks.
- Bound retries for ledger writes and alias migration. After `preferences.ledger.optimistic_attempts` conflicts (default 2), the final scan runs under both locks.
- Check the TypeScript engine with scriptc, build six POSIX targets without uploading binaries, and smoke-test the native hook probe on Linux and macOS.

## 0.85.0

- Require review of commits shown only as new headers in a Git range-diff before landing.
- Avoid duplicate friction filing proposals for occurrences addressed by a closed issue.
- Plan review-chain commands from the existing review proofs with `land-check --plan`. Enable inline advice with `preferences.review.chain_plan: advisory`.
- Add an opt-in TypeScript workspace with pinned Node and pnpm, source-mode tests, and path-filtered CI.

## 0.84.0

- Accept reviewed linear rebases without trying to chain merges inside the target history.
- Record a range-diff and the reviewed fix above it together, inspect historical scope with `scope --head`, and print recovery commands for invalid ranges and capped rebase reviews.
- Accept non-blocking findings and severity counts in review reports.
- Stamp new ledger events with the installed skill version and group older rows as `unknown` in `history --by-skill-version`.
- Report projected ledger phase costs from synthetic CI fixtures and show signed CLI latency deltas on PRs and in release dry runs.

## 0.83.1

- Enforce the review-round limit for selection and dispatch verification, and route capped work through a configurable decision recorded in the ledger.
- Allow one final review of a fixed range by default and show review overruns in supervision.
