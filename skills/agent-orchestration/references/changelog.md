# Orchestrator changelog

## 0.82.1

- Bound merged-result check output, report failure causes, and provide a working target-tip setup before retrying.
- Since v0.82.0, decision-only `land-check` requires a fetched default remote even with `--base`.
- Resolve exhaustion report identities through the active harness and reuse generated IDs across retries.

## 0.82.0

- Capture recurring orchestration friction automatically and rank signals and linked issues in the board.
- Hold stale-base landings until the branch is updated or repository policy supplies merged-result evidence.
- Count recurring exhaustion reports by conversation and configurable deduplication window.

## 0.81.1

- Reuse independently reviewed fixes within a wider review delta and preserve findings across explicitly reviewed target merges.
- Share one cached ledger snapshot across launch capacity checks and implementer ranking.
- Guard dispatch ledger costs with AST checks and deterministic workload tests.

## 0.81.0

- Separate transient model capacity failures from quota exhaustion with configurable per-model backoff.

## 0.80.0

- Add bounded advisory calibration for implementer selection and launch, with an opt-in evidence ranking and a snapshot discount.
- Report calibration coverage and chronological predictive checks with `history --calibration --check`.

## 0.79.0

- Compare implementer outcomes across matched complexity and risk strata with `history --compare`, including review-only attempts, elapsed time, token use, and evidence coverage.
- Inherit available implementer effort, run identity, complexity, and risk when recording an independent review.
- Apply conditional grants and show skipped-grant notes when preparing a launch.
- Evaluate fast-tier headroom using quota samples strictly before the run start. Skip informational readings and report ambiguous approval for missing, conflicting, or stale evidence. A sample expires at its recorded reset or once it is older than its window length, with a 24-hour limit when the window length is unavailable.
- Share candidate ranking across selection, launch, escalation, and rebalancing while preserving existing dispatch decisions and output.
- Add advisory quota projections, opt-in reserve and surplus ranking, and `history --pacing`.
- Respect owner pauses when suggesting or applying pool changes through `rebalance`. Require an active emergency-effort grant on the destination before suggesting a move at that effort.

## 0.78.0

- Use `select --run-id auto` to record a provisional selection and `dispatch-check --selection ID` to bind it to a worker turn in one fewer call.
- Exploratory `select` calls without `--run-id`, `--ref`, or `--plan` leave follow-up and gate state unchanged. They show existing due follow-ups when applicable without creating a resume entry or stamping undated follow-ups.
- Rank tracked backlog issues by recurring friction, blocking cost, severity, reach, and effort or risk.
- Reuse backlog scores in retros and suggest linking recurring friction to a matching issue.
- Record quota history for saved probes, throttled per provider, group, and window. Set `preferences.ledger.quota_sample_min_minutes` to override the 15-minute default (0 disables throttling). A change of at least 2 percentage points bypasses throttling. A reset that changes by over 60 s, or appears or disappears, bypasses throttling.
- Record post-merge reverts with `log --event revert --ref ITEM`, optionally with `--pr-head`, `--revert-sha`, and a redacted `--note`.
- Persist `red_ci` on review rounds when matching forge checks show a failure or completed green evidence, independently of the clean-review warning preference.
- Reuse active ledger summaries across appends and read selection receipts, dispatch checks, reverts, and quota samples through the shared history reader.

## 0.77.1

- Report the rejected review evidence value and its position, with a suggested result label.
- Report invalid review head, reviewer, and implementer fields individually and suggest unique model matches from the effective catalog.
- Chain merge-resolution and fix-delta reviews in either commit order. Use a runnable full-range review command when merge history cannot be chained.
- Require delta reviews to resolve findings recorded on intermediate commits. Report any remaining delta when a merge-resolution review stops at the merge commit.
- Speed up selection by sharing one ledger scan across ranking passes, skipping unrelated rows before decoding, and caching compact archive summaries. Set `AO_LEDGER_CACHE=0` to bypass the archive cache.

## 0.77.0

- Limit emergency and fast approvals by complexity, risk, role, or recorded quota headroom, and explain skipped grants during selection and escalation.

## 0.76.0

- Record indefinite owner pauses for a plan, item, or ref and enforce them during selection, dispatch verification, supervision, and follow-up resumes.
- Board version acknowledgements no longer repeat unchanged owner questions. Set `preferences.board.owner_question_reminder_hours` to change the 24-hour reminder interval.
- Read raw text or JSON handbacks from a file or stdin. Summarize declared status and detected delivery, then prompt for verification or request evidence for an expected PR when needed.

## 0.75.1

- Add GPT-6.3 Astra to the emergency model catalog with scores for low through max reasoning efforts.

## 0.75.0

- End emergency and fast approvals when a probe observes the next quota reset, with an optional backstop and a configurable usage drop.
- Grant fast or ultrafast service per provider and verify dispatches against the approved speed.
- Accept slower service during dispatch verification, including default or standard flex when a legacy grant expects fast. Faster or unknown tiers still fail.

## 0.74.2

- Reject unknown assets preference keys in `orch.py check` and print exact repairs for likely typos.
- Require a merge commit for stale-base updates. Retry `land-check` with the live range for forge invocations and refresh any prior receipt before a forge operation.

## 0.74.1

- Record confirmed implementer design blocks with `handback --design-block` and exclude them from early-handback limits by default. Update installs together because older installs reading a `blocked-design` row omit it from the handback count (so `escalate --cause status` may escalate sooner) and warn that the attempt already has a complete.
- Report when the across-task handback count would demote the current rung in `select` while keeping retries scoped to the repo and ref.
- Print a full-range review command when Git cannot verify a merge. For a stale base, review the full range if the head contains the base, or update the branch, push, and rerun the landing check.
- Document the Git 2.38 minimum for merge-chain verification and report the installed version when an upgrade is needed.

## 0.74.0

- Carry clean review evidence across consecutive automatic base merges and audit the merge SHAs in the ledger. Review resolutions and later commits separately when needed.
- Add opt-in GitHub check evidence for the exact pull request head in the built-in landing adapter.

## 0.73.7

- Include forge CI evidence repairs in the final review-round action and suppress repeated draft landing advisories for the same head.
- Apply the same configured early handback limit and time window in implementer status escalation, handback, and selection. A zero limit keeps explicit status escalation on the ordinary quality path.

## 0.73.6

- Classify final implementer reports, record incomplete turns, and route the first retry or repeat escalation from the ledger.
- Print a single corrected logging command when an incomplete-turn receipt needs more fields.

## 0.73.5

- Tell reviewers which checks passed at the reviewed head so they can skip covered suites and classify findings in one pass.
- Check committed text-only deltas against configured changelog fragment paths and preserve the existing code review across qualifying changes.

## 0.73.4

- Surface skipped review escalation and missing redesign links from the decision ledger.
- Advise plan owners to log friction when an item is blocked or needs an owner decision without a matching ledger event.
- Report available head CI evidence during review and skipped draft lanes during landing checks. Warn on failed required checks at a clean review by default.

## 0.73.3

- Reject ambiguous leading `./` in high-risk globs and negated production pattern classes with repair guidance.
- Allow repository policy to select the production-check remote and report its source.

## 0.73.2

- Let follow-up-only review rounds clear the findings gate before the cap. Set `preferences.review.block_followups_before_cap` or the repo's `Review-options` override to retain the pre-cap hold.
- Amend explicit findings resolutions on the same reviewer run. Landing holds print commands that import the actual review verdict.

## 0.73.1

- Allow eligible same-family range-diff reviews while preserving configured cross-family requirements and independent reviewer runs.

## 0.73.0

- Rank eligible implementer rungs using recent measured review, rework, and escalation costs when sufficient history is available.

## 0.72.8

- Clarify repository name and checkout selectors for review and landing commands.
- Set explicit publish modes in worker briefs and preserve independent review when nested reviewers are unavailable.

## 0.72.7

- Reject credentials and query strings in new review report links while preserving fragments and existing evidence.
- Verify production revisions against one selected remote default branch, with recovery guidance for shallow or single-branch checkouts and missing remotes.
- Report changes to blocked item reasons.

## 0.72.6

- Parse continued flow collections in assets so retro cap checks detect misplaced active-harness overlays without confusing quoted or unrelated nested values.
- Withhold retro exemptions for misplaced active-harness settings in block YAML and single-line lists; parse flow-list key-value items as single-pair maps.

## 0.72.5

- Verify merge update resolutions, including gitlink changes even when submodules are ignored, and carry review evidence through clean automatic merges.
- Show the merge review option in command help and report the Git version needed for remerge diffs.
- Reject unsafe negated classes and impossible path globs in repository policy checks; document case-sensitive matching.

## 0.72.4

- Accept independent fresh-context reviews from any model unless a repo or scoped policy requires another family; exclude implementer runs.

## 0.72.3

- Read Claude spend caps as quota windows, including explicit exhaustion and optional reset-day notes.

## 0.72.2

- Preserve findings recorded under inferred repository names when policy history was previously unnamed.

## 0.72.1

- Preserve implementer identity across repository names when checking review evidence.

## 0.72.0

- Preserve review findings across repository name changes and transitive aliases using checkout history and commit anchors, including `checkout_head` on review rows. Warn about alias cycles.

## 0.71.2

- Withhold retro cap exemptions when another overlay holds an active-harness key split across lines (`demo` then `: …`, or `?` then `demo: …`) as the first child of a key or after a sibling key. Multi-line flow collections are not inspected; quoted values, plain scalars and flow collections keep the exemption.

## 0.71.1

- Hold landing when a delta review omits a late finding on its predecessor, including across an earlier incomplete delta.

## 0.71.0

- Show the active P0–P4 scale in `severity`, full help, and invalid-severity guidance; validate base and harness definitions in assets checks, and use defaults for malformed definitions or unreadable help inputs.
- `review-round` prints the exact `orch.py escalate` command once blocking findings attributed to one implementer on one item (`--ref`) in the same repository, counted since that implementer's last escalation, reach `preferences.escalation.findings`, and prints a `--cause rework` command for a redesign below that threshold; clean rounds print none. `escalate --cause findings --role implementer` without `--findings` derives the count from the same rounds.

## 0.70.10

- Allow identified same-family full reviews with non-blocking follow-ups to supersede earlier findings.
- Keep findings held when an intermediate full review omitted commits later reintroduced by a rebase; allow full reviews of the current or equivalent patch to supersede findings after squashes, rewritten rebases, or merge commits.
- Redirect same-provider failure retries to selection when provider or group policy, groups, or model lists are unreadable; retain other recovery actions and the refusal family limit, and report the assets check.

## 0.70.9

- Withhold retro cap exemptions for discarded overlay lines naming the active harness through anchors, tags, or explicit complex keys, including tested dotted keys and flow-map forms.

## 0.70.8

- Clarify the 0.70.6 retro cap change (no behaviour change in this release): a discarded line in another harness overlay withholds the exemption when `<harness>:` or a dotted `<harness>.preferences`/retro key naming the active harness opens the line or follows `- `, `{`, `[` or `,`. This covers list items, lines under list items, flow maps and deeper-indented continuation lines, including `- - {…}` and block-continued flow maps that 0.70.5 granted.
- Require `--repo-name` to match the inferred or declared checkout identity, or map it to that identity in `preferences.ledger.repo_aliases`, including when `--base` is supplied.

## 0.70.7

- Exclude only the affected provider when its `policy`, `groups` or group `models` cannot be read, so `select` can still dispatch a healthy provider, and name the reason in the selection note (with `--full` for reviewers).

## 0.70.6

- Preserve retro cap exemptions for unrelated inactive overlay lines, withhold them for `harnesses.`-prefixed keys naming the active harness, and improve `check` diagnostics for malformed flow maps and dotted keys, including flow key paths and line numbers and repairs without an active harness.

## 0.70.5

- Withhold retro cap exemptions when a harness overlay line may set the active harness's retro settings but is misplaced or unreadable: lines inside lists of maps in other overlays, leaf-less keys naming the active harness, or its dotted `preferences` or retro keys, under `harnesses`, and flow maps below `preferences`; `check --assets` now also flags flow maps that carry retro settings, including in inactive overlays.

## 0.70.4

- Report malformed provider groups, models, and policies in `check` instead of crashing, and make `select` treat every model of a provider as `avoid` while its `groups`, any group, or any group's `models` cannot be read.

## 0.70.3

- Report duplicate provider IDs before editing follow-ups or scheduling Codex timers.
- Also hold `history` (except `--gates`), `history --usage`, `snapshot`, `rebalance`, `schedule-codex tick` without `--calendar`, and `ledger-check` when it reads the checkout's policy, while that policy exists but cannot be read; each names `policy --check --repo-dir <dir>`.
- Reject malformed active harness overlays before granting retro cap exemptions.
- Honor the policy of a selected subdirectory checkout (`--repo-dir`, `--repo` or a launch spec's `repo:`) in `policy`, `launch` and the other project option readers, falling back to the repository root; without a selected checkout, commands keep using the root policy, and the `prod-check` repair action names the checkout to check.
- Hold commands that apply the selected checkout's project options (`launch`, `select`, `tick`, `board`, `item`, `plan`, `decide`, `report`, `failure`, and `review-round` for the local repository) when that policy exists but cannot be read, and name `policy --check --repo-dir <dir>`; `log` still records ledger rows, and `land-check`, `prod-check` and `defer` still record gate telemetry. Use the selected subdirectory policy in `failure` and `review-round`.

## 0.70.2

- Reject malformed overlay retro settings before granting a cap exemption.
- Apply the repository root's policy when `prod-check`, `policy`, `report` or `failure` selects a checkout subdirectory; `prod-check` still uses a subdirectory's own policy when it has one.
- Preserve the strictest model restrictions when quota probes omit overlapping or name-only groups, and exclude policy-only groups from quota readers.
- Clarify v0.70.0: Antigravity uses probe.home; Codex uses codex_home, and group policies only add restrictions.
- Stop commands that apply provider settings, including `probe`, `land-check`, `followups`, `log`, `history` and `usage`, while two provider entries share an ID, ignoring case; `check` still reports the duplicate, and the commands work again once the entries are merged.

## 0.70.1

- Reject provider IDs in `assets.yaml` that differ only in case: commands that resolve a provider stop and name the ID until the entries are merged, keeping the most restrictive state.
- Reject upstream retro drafts that reference a known consumer repository.
- Resolve provider IDs and aliases without case sensitivity so provider and group policies apply to harness-discovered offers.
- Preserve model group policies when a quota probe stops reporting their models without treating stale groups as quota observations.

## 0.70.0

- Per-account probes and group policies: `probe.home` applies to Antigravity only, and `check` rejects it for Codex, which keeps `codex_home`. Group policies only add restrictions: a provider `avoid` turns off every group, and a model is avoided when any group that lists it is `avoid`.
- Probe separate Antigravity and Codex account homes and apply inherited or overridden policies per model group.
- Use GitHub redirect URLs for upstream retro references in tracking comments and reports to avoid backlinks.
- Hold landing when an explicit ledger name disagrees with the declared repository identity and no base is supplied.
- Apply severity-based daily cap exemptions to owner-approved retro dispatches and retain the approval reference on dispatch and cap hold records.
- Reject placeholder values for owner approval references on retro dispatches.
- Require a worker role and a canonical checkout identity before emitting failure completion flags. Keep role inference for unambiguous active selections under instance caps.

## 0.69.0

- Apply optional instance caps to selection, deferral, and quota recovery, with repo-scoped reservations and executable completion commands.
- Readmit child retries and replacements through a fresh selection when instance caps are configured.
- Reject unknown retro settings in repository policy and personal preferences before filing or dispatch can use a cap exemption.
- Warn about invalid repository cap exemption values in the general check and hold filing and dispatch until the value is fixed.
- Reject null or empty `cap_exempt_severity` preferences. A null or empty `retro` map still inherits settings.
- Keep the dispatch entry lane as a floor for directories under symlinked parents and when Git index output contains names that cannot be decoded.
- Carry predecessor findings through delta rounds with findings, regressions, or design gaps, preserve cross-family full-review supersession across successive range-diffs, and report malformed review range keys with a landing hold.
- Include the repository, item reference, and worker role in every failure log hint so completion records keep their identity across checkouts.
- Recover from per-minute token and request throttling with a bounded retry and a fresh-context resume. Optional provider `tpm_limit` can skip the same-context retry for oversized requests.
- Format upstream retro issue URLs as inline code in local tracking comments to avoid GitHub cross-references.
- Block automatic upstream retro filing when the title or body contains a term from the repository guard's private-terms list.
- Normalize checkout selectors before running commands, require a traversable path that preserves checkout identity for landing, and name the supplied selector when its value is empty.
- Let clean full reviews from any model supersede earlier predecessor findings across successive range-diffs when the review run identifies the reviewer.
- Record explicitly approved owner-decision retro dispatches against the daily cap with `--owner-approved EVIDENCE-REF`.
- Coalesce repeat cap holds by issue and severity within the configurable `Retro.hold_dedupe_minutes` window while retaining them in the held list.
- Hold retro filing and dispatch when a malformed policy declaration or ambiguous assets setting could silently enable a cap exemption.
- Validate the base and active harness lane defaults before applying a repository lane override. Report repairs at the configured source.
- Direct policy checks to repair invalid retro settings before retrying.
- Keep owner approval evidence on retro cap holds and show the approval retry command when a dispatch needs authorization.
- Validate approval references and preserve valid references when a dispatch retry needs corrected paths.
- Accept `--repo-dir DIR` on every checkout command and keep existing `--repo DIR` calls working. Invalid checkout arguments on those legacy selectors print a corrected command without writing gate telemetry.

## 0.68.0

- Require a priority for new retro filing reservations, audit severity-based cap exemptions, and list pending dispatch holds in priority order.
- Attribute friction to the skill's retro across consumer repositories when its repository is approved in assets, and report upstream findings linked during a retro.
- Allow retros to file and deduplicate GitHub issues for upstream skill repositories approved in assets.
- Recognize the first assets key during edits of UTF-8 files with a BOM and preserve the BOM on write.
- Name the assets file when invalid assets prevent release notices.
- Hold landing for unresolved findings on predecessors of a reviewed delta, including patch-equivalent ranges and earlier links in the delta chain.
- Keep selection, completion, and retro log events out of the default ledger when replaying with `--now`. Retro replays still check existing claims.
- Share the core ledger module with forge reference matching and remove stale test lint exceptions.
- Use the highest reservation priority for retro dispatches and reject invalid repository cap exemptions.
- Bound pending hold output and summarize recent exempt dispatches.
- Classify dispatch directories, including paths with a trailing slash, using the strictest applicable lane and the default for uncovered descendants.
- Reject wildcard dispatch paths and reject commas, semicolons, and trailing periods in Markdown Files entries.
- Document that retro dispatch exits 1 when the repository policy is unreadable, even without Retro lanes.
- Check the Codex workspace before rendering a resume timer, and name any unreadable catalog passed with `--catalog`.
- Define named repository policy validators at module scope and bind only their required dependencies.

## 0.67.0

- Show the generic repair action when tier floor errors appear alongside other asset errors.
- Print the full ledger path when an escalation cannot be recorded.
- Report a repair action for non-mapping assets files instead of crashing while reading or updating them.
- Validate the launch spec and any referenced plan before rendering a scheduled Codex resume.
- Classify retro dispatches by repository paths and recheck the final PR diff before applying the required review, owner decision, or landing verifier.
- Restore Codex quota reset detection when expired windows contain a usage value, even if it is unreadable.
- Skip malformed quota observations from Codex, Claude, and Antigravity, and report invalid configured group names, percentages, and model lists in `check` and `probe`.

## 0.66.1

- Report a missing Current state section, malformed tier floor overrides, and escalation ledger write failures with the repair to make before retrying.
- Clear a stale launch payload when tier floor validation fails.
- Require keyword arguments for availability matching and test the dispatch helper signatures.
- Default retained Antigravity quota groups without a status to `ok`.
- Skip Codex quota windows with invalid numbers or reset timestamps outside the UTC date range.
- Keep grouped quota probes usable when a retained group has no usage data.
- Skip Codex quota windows with out-of-range reset timestamps.
- Forward the absolute plan directory when scheduling a Codex resume with `--plans-dir`.
- Validate managed plans and their directories before rendering a scheduled Codex resume.
- Remove a duplicate Counter import flagged by the repository lint check.
- Use `orch.py failure --dry-run` to preview the retry decision without writing friction. Replays with `--now` require an explicit ledger location to record friction.
- Apply the same replay safeguard to reporting events and explicit friction logs.
- Report malformed `providers` entries in assets files with repair instructions in `orch.py check` and `select`.
- Fix scheduled Codex resumes for launches that include a plan.
- Refactor dispatch offer handling to use named fields and keyword arguments.
- Add regressions for landing receipt policy, gate decisions, and gate telemetry, and give landing follow-ups their own module.
- Report malformed assets `providers` with an explicit repair action in `check`, `select`, `failure`, `launch`, `escalate`, `defer`, and `rebalance`. Validate before filtering harness offers and accept an empty mapping as an empty provider list.
- Clear stale launch payloads when assets validation or access fails, and report an invalid `providers` shape during `defer --user-hold`.
- Report invalid provider status or policy even when harness filtering would remove every offer. In this case `select` and `escalate` exit 1 instead of 2, and `launch` and `defer` report the invalid value instead of asking for offers.
- Preserve existing launch payload files during `launch --run-resume`, and warn when a stale launch payload is a symlink without removing it.
- Clarify that `defer --user-hold` rejects any malformed `providers` value, including booleans, numbers, strings, mappings, and lists with non-mapping entries.
- Make dispatch helper arguments keyword-only and move below-tier fallback into its own module.
- Fix decision routing when creating a plan item with a ref and state.
- Add regression coverage for plan rendering, lifecycle updates, locking, sync, and redaction.

## 0.66.0

- Infer the decision-only landing range from the fetched default branch and record clean delta reviews that resolve earlier findings in one call.
- Accept structured review reports and print follow-up recovery commands that clear stale entries or re-key them without dropping YAML comments.
- Normalize legacy forge follow-ups and board joins, and keep new completions separate from closed historical attempts.
- Emit worktree and forge CLI publication commands for cross-repository dispatches and store the target repository in dispatch receipts.

## 0.65.0

- Apply verified worker notices, milestones, and snapshot replays to managed items with durable event and successor dispatch receipts.
- Emit a current item and forge observation receipt at each managed batch boundary.
- Show valid choices, corrected command examples, and flag hints when CLI inputs are rejected.
- Report the assets file and provider field when a provider enum value is invalid.
- Record redacted gate holds and resolutions, and report per-gate counts and median waits with `history --gates`.
- Flag gates with a high manual-clear share in `retro-check` using `preferences.retro.gate_manual_clear_ratio` (default 0.3).
- Verify effective worker settings and active spend approvals after dispatch, including inline verification when recording a managed child.
- Record redacted dispatch outcomes and report missing harness evidence explicitly.
- Record cross-family range-diff reviews after a rebase with `review-round --rebase-from`.
- Print the range-diff recording command when `land-check` needs fresh review evidence after a rebase.

## 0.64.0

- Bind landing decisions to the live forge range, review evidence, and effective policy. Validate the receipt before queueing or merging.
- Reuse qualifying patch-equivalent review evidence after a rebase. A configured signal still needs trusted attestation for the current forge item and head.

## 0.63.5

- No orchestrator-facing changes.

## 0.63.4

- No orchestrator-facing changes.

## 0.63.3

- No orchestrator-facing changes.

## 0.63.2

- The skill entrypoint links to no-python.md for manual classification, tier and effort selection, the orchestrator ladder, escalation, failure-mode retries, review and landing, and plan reporting.
- Follow shorter command routes for quota recovery, supervision, review, Codex scheduling, and orchestrator launch. Apply scoped review requirements at landing and use nonempty discovery for launch.
- Read the final `ok:` line after an `orch.py status` update.
- When `land-check` offers an authorized review exception, ask the owner to record it after the repo’s approval process.

## 0.63.1

- No orchestrator-facing changes.

## 0.63.0

- Provider refusals (reworded retry, instance switch, family limit): see supervision.md under Failure-mode retries.
- Early implementer handbacks: see escalation.md under Triggers and command; ranking after repeated handbacks: see selection.md.
- Owner thread field in plans: see supervision.md under Durable orchestration state.

## 0.62.0

- Explicit service tier on every dispatch and resume: see harnesses.md under Service tier at dispatch.
- Fast usage without current approval in history and tick, plus provider default checks: see usage.md under Capture (Service tier and Approval).

## 0.61.0

- Time-only quota resets use preferences.quota_reset_timezone: see quota-errors.md under Reactive error parsing.
- Codex subagent rollouts keep their own identity during thread attribution: see usage.md under Capture (Window inference).

## 0.60.0

- Owner decisions and finished plans: see supervision.md under Owner decisions and Plan closure.
- Child progress relays and Release notices: see supervision.md under Completion notices and Skill updates.
- Operational facts and visible-change reports: see SKILL.md Step 7.
- Follow-up expiry: see fallbacks.md under Follow-up kinds and due rule.

## 0.59.0

<!-- Baseline for threads created before per-thread acknowledgements. -->
