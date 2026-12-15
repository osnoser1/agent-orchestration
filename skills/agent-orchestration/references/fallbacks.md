# Fallbacks and follow-ups

Use this file for provisional work, staged work, and due follow-ups.

## Preferred-model fallback (`preferences.ui_fallback`) and follow-ups

Use [Step 3](../SKILL.md#3-choose-model--effort) to select for the item and follow the `action:` line. Carry provisional status into the brief and apply the [approval gate](../SKILL.md#7-decide-ask-report) if the decision asks once.

## Below-tier handling (`preferences.below_tier`) and follow-ups

Use [Step 3](../SKILL.md#3-choose-model--effort) to select for the item and follow the `action:` line for stage, hold, or dispatch. Treat the final decision as authoritative for pre-flight and policy stops.

- **Phase 1** runs now on the best usable below-tier model and covers low-risk preparation only: read the code, plan the approach, write the failing tests, confirm red. Set [the brief's phase](brief-template.md#inputs-and-defaults) with `launch --phase prepare` or a hand-written `PHASE:` block. Record the boundary in [durable state](supervision.md).
- **Phase-boundary switch**: when Phase 1 ends, switch the **same** child in place to the target model at once, even while its pool is still exhausted, for **Phase 2**: the risky change, destructive steps, and review. Then:
  - Send one continue message now only for a (harness, provider) pair whose own-provider quota stops resume automatically, verified or observed (`references/harnesses.md`, Scheduled resume column); the run stops on quota and resumes at renewal.
  - For an unverified pair, send nothing now and let the scheduled resume start Phase 2.
  - A harness that cannot switch in place defers the new Phase 2 child (brief plus Phase 1 results, `references/harnesses.md` step 3) until `earliest_reset + 2m`.
  - Use the [scheduled resume procedure](harnesses.md#quota-recovery-switch-in-place-new-child-or-scheduled-resume).
- **Per-minute throttling**: run `failure` and use its [rate-limit recovery](supervision.md#failure-mode-retries).
- **Quota stop mid-task**: when quota recovery gets a `STAGE` plan, a child whose remaining work is Phase 1 preparation switches to the below-tier model; a child already in the risky change, destructive steps, or review (staged or not) keeps its tier-meeting model and waits for renewal (`references/harnesses.md` step 4). At the `earliest_reset + 2m` wakeup, re-run `select` and switch in place to whichever tier-meeting model renewed first.

**Provisional dispatch**: mark the work `[provisional]` in the report. The bound selection receipt carries that status into the ledger. For a manual selection log, pass `--provisional`. Apply the [high-risk reviewer gate](review.md#reviewer-selection) when applicable.

## Follow-up kinds and due rule

Run `scripts/orch.py followups --due --available <pairs>` and follow its `action:` line. Clear the follow-up after a verified launch or resume using `orch.py followups --done <ref>`. When stale entries are reported, run `orch.py followups --stale` and follow its `action:` line.
