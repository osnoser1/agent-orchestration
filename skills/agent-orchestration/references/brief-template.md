# Brief template

One outcome per child. Supply known facts directly so children skip re-discovery. Give reviewers the raw diff or shared evidence pack so judgments stay independent. [Verify dispatch](harnesses.md#verify-dispatch) as the caller using the settings in the brief.

```
GOAL: <one-sentence outcome>
WORKSPACE: <paste the block emitted by item --dispatch when present; see harnesses.md#cross-repository-dispatch>
OWNER_LANGUAGE: <resolved tag> for all owner-facing text, including interim notes, questions, and reports. Carry it through compaction and handoffs.
ACKS: Omit routine acknowledgments unless report_acks is enabled. Handle "no reply needed" silently.
SELECTION: <exact provider instance, model, and effort from select>
SERVICE_TIER: <service_tier from select>. Keep this tier for native subagents that inherit the parent setting.
PUBLISH_MODE: <draft+hold | ready+hold | queue-on-publish; use policy --review-required yes|no, then apply review.md>
WORKER_SELF_REVIEW: <pass depth from Worker-self-review or user assets>
SELF_REVIEW_CAP: Record each pass with `review-round --self --ref <item> --run-id <pass-id>` and follow its `action:` line (references/review.md).
PHASE: <for staged work, name the [Phase 1 or Phase 2 boundary](fallbacks.md#below-tier-handling-preferencesbelow_tier-and-follow-ups)>
CONTEXT / KNOWN FACTS: <exact paths, findings, decisions already made>
CONSTRAINTS: <if a repo skill requires reviewer subagents before publishing and you cannot launch them (including when WORKER_SELF_REVIEW is not `full`), run WORKER_SELF_REVIEW in-session, publish with a hold, and record the skipped step under ## Obstacles / not verified; the orchestrator runs independent review; read target repo AGENTS.md/CLAUDE.md first; name this phase's repo skill/command from repo policy (`references/repo-policy.md`) explicitly when present (e.g. "use the open-pr skill", "land with bun run land <pr>"); scope boundaries (follow `review-round` for capped findings and file other out-of-scope findings as separate issues linked from the PR body); size budget (expected files and lines) and "no new dependency unless the brief allows one" when the task builds tooling, scripts, or infrastructure (`references/verification.md`); design checkpoint trigger if user-visible taste decision (`references/verification.md`); doc review-loop (max 3 passes) if editing agent-facing docs; on a non-notifying surface (`references/supervision.md`) where the child can reach the orchestrator (the `Continue` tool in `references/harnesses.md`; supply the orchestrator's conversation ID), message it at each milestone: PR opened, PR landed or ejected from a landing queue, blocked, finished>
WAITING: one wait, one turn. For any wait over a minute, use <the orchestrator pastes the wait from the Wait column of `references/harnesses.md` for this child's harness, e.g. `t3_background_wait` in T3 Code> or one blocking command with a long timeout; done when the awaited command has exited and you have read its output. Every poll is a full model turn that carries the whole conversation and spends quota; when you must re-check, sleep at least 30 s between checks.
VERIFICATION: <exact commands and evidence from the [verification gate](verification.md#evidence-proportional-to-user-priorities)>
REPORT (short, required): Put STATUS: DONE | BLOCKED | INCOMPLETE | ESCALATE on the first line so the coordinator can classify the handback. On ESCALATE stop and report ASSESSMENT (your re-score: size, uncertainty, deps, consequences, verification), Goal, Findings, Attempts (what you tried and why it failed) · what changed · exact command + output/visual evidence · doc review-loop passes when agent-facing docs changed · commit/PR (link back to originating conversation if launched as a new top-level conversation) · closing `## Obstacles / not verified` section
REVIEWER ONLY: Reviewed head <full SHA>. Passed CI checks at this head <names or none>. Suite override <reviewer_runs_ci_suites>. With passed checks and the override off, run focused tests for changed code and reproduce findings. Skip suites those checks covered. With no verified checks or the override on, follow VERIFICATION for suites. Use property or fuzz checks only for grant/reject logic and size them to the change.
REVIEWER ONLY: Report every finding you can see in the first pass and classify each one. On a delta, block on the classes the repo review policy treats as blocking (defaults: regression-vs-base, security, data-loss). Keep the original class of any unresolved prior blocking finding. Classify other findings as follow-up or accepted-risk and give a reason.
REVIEWER ONLY: End with `VERDICT: clean|findings|regression|design-gap` (one value). For findings add `FINDINGS: CLASS=COUNT ...` using classes from `review-round --help`; a clean verdict may include only follow-up and accepted-risk counts.
REVIEWER ONLY: Check descriptions of changed user-visible text or behavior for surface, trigger, and limits on its effects. Flag wording that could imply blocking, navigation, or a forced action the behavior does not perform.
- Before `VERDICT: clean`, read CI state once for the reviewed head and list each skipped lane under `## Obstacles / not verified`.
IF BLOCKED: stop before irreversible work and report STATUS: BLOCKED. For a quota-blocked peer, immediately tell the coordinator BLOCKED-ON-PEER <thread> <reset time or unknown>, with the error and remaining work. Stop with STATUS: ESCALATE if the task proves harder or riskier than briefed.
```

The `ESCALATE` handover format comes from [claude-code-multi-agent-orchestrator](https://github.com/mdharastani-pixel/claude-code-multi-agent-orchestrator); answer it with `orch.py escalate --cause status` (`references/escalation.md`).

Resolve `OWNER_LANGUAGE` from assets, repo policy, then the owner's message language. From a child's report, relay to the user only the one-line summary per `SKILL.md` Step 7 (**Reporting to the user**). Keep the details in the PR body or report.

The orchestrator owns independent review. Workers use tests and a diff read for `cheap` self-review. A worker may launch a reviewer only when the brief explicitly sets `full`; if launching is unavailable, perform that review in-session. `none` adds no self-review beyond the brief's required verification.

Require a child that creates or edits agent-facing docs (`AGENTS.md`, `CLAUDE.md`, skills, or references) to run the target repo's writing guide (or `writing-for-agents` when none exists) as review → fix → re-review, capped at 3 passes, with the rounds reported; the independent review repeats it (`references/verification.md`). `## Obstacles / not verified` lists skipped checks, missing tools, unverified branches, residual doc-review findings, or `"None"`.

Fill the reviewer-only fields with the [review verification procedure](review.md#re-reviews-and-evidence-packs). Use the same out-of-scope rule as for implementers.
