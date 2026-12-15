"""Review recovery when a delta has no tree changes."""

import json
import shlex
import subprocess
import unittest

from tests._isolation import isolate_module
from tests.test_merge_update_226 import MergeFixture

setUpModule = isolate_module


class EmptyDeltaResolutions(MergeFixture, unittest.TestCase):
    def empty_commit(self):
        self.git("commit", "--allow-empty", "-qm", "metadata only")
        return self.git("rev-parse", "HEAD")

    def select_target(self, base, head):
        self.range = ["--base", base, "--head", head]
        self.cli("scope", "--repo", str(self.checkout), "--base", base, "--head", head, "--ref", self.ref,
                 "--author", "pool-a:engine-a@high", "--author-role", "orchestrator")

    def full_command(self, base, head, run):
        args = ["orch.py", "review-round", "--repo-dir", str(self.checkout), "--repo", "example", "--ref", self.ref,
                "--base", base, "--head", head, "--catalog", str(self.catalog)]
        return (shlex.join(args) + f' --from-report "$REVIEW_REPORT_FILE" --resolves {run}'
                ' --run-id "$REVIEW_RUN_ID" --evidence "$REVIEW_EVIDENCE" --reviewer "$REVIEWER" --implementer "$IMPLEMENTER"')

    def follow(self, command, run):
        report = self.root / "report.md"
        report.write_text("VERDICT: clean\n")
        values = {"$IMPLEMENTER": "engine-a", "$REVIEWER": "pool-b:engine-b@high", "$REVIEW_RESULT": "clean",
                  "$REVIEW_EVIDENCE": "checks:green", "$REVIEW_REPORT_FILE": str(report), "$REVIEW_RUN_ID": run}
        args = [values.get(arg, arg) for arg in shlex.split(command)[2:]]
        self.assertEqual("action: review complete", self.cli("review-round", *args).splitlines()[-1])

    def delta_hold(self, output, prior, head, run, command):
        self.assertEqual(f"action: hold review; delta {prior}..{head} is empty; cannot resolve {run} from this delta; "
                         f"verify the fixes with a full review: {command}", output.splitlines()[-1])

    def test_post_merge_findings_use_landing_policy_without_repeating_merge_review(self):
        self.scope()
        _, base, merge = self.merge_update(True)
        classes = ("security", "data-loss", "regression-vs-base", "hang", "false-pass", "other")
        blocking = (*classes, "unclassified", "regression", "design-gap")
        nonblocking = ("follow-up", "accepted-risk")
        for finding in (*classes, *nonblocking):
            self.record(finding, merge, "--finding-class", finding, base=base, result="findings")
        for result in ("regression", "design-gap"):
            self.record(result, merge, base=base, result=result)
        self.record("unclassified", merge, base=base, result="findings")
        head = self.empty_commit()
        before = self.ledger.read_text()
        for run in blocking:
            with self.subTest(run=run):
                held = self.record("empty", head, "--delta-from", merge, "--resolves", run, base=base, rc=1)
                self.delta_hold(held, merge, head, run, self.full_command(base, head, run))
                self.assertEqual(before, self.ledger.read_text())
        for run in nonblocking:
            self.record(f"{run}-fixed", head, "--delta-from", merge, "--resolves", run, base=base)
        fixed = self.advance("fix after merge")
        for run in blocking:
            self.record(f"{run}-fixed", fixed, "--delta-from", merge, "--resolves", run, base=base)
        rows = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        for run in (*blocking, *nonblocking):
            self.assertIn([run], [row.get("resolves") for row in rows])

    def test_landing_legacy_empty_resolution_reviews_current_tree(self):
        self.scope()
        self.record("finding", self.head, "--finding-class", "security", result="findings")
        old, base, merge = self.merge_update(True)
        self.record("predecessor", merge, "--merge-from", f"{self.base}..{old}", base=base)
        head = self.empty_commit()
        self.select_target(base, head)
        self.record("empty", head, "--delta-from", merge, base=base)
        rows = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        rows[-1]["resolves"] = ["finding"]
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rows))

        full = self.full_command(base, head, "finding")
        review = self.record("retry", head, "--delta-from", merge, "--resolves", "finding", base=base, rc=1)
        self.delta_hold(review, merge, head, "finding", full)
        action = self.land(risk="low", rc=3).splitlines()[-1]
        prefix = "action: hold landing; verify the listed fixes and record each review with "
        self.assertEqual(prefix + full, action)
        self.follow(action.removeprefix(prefix), "full")
        self.assertEqual("action: land now", self.land(risk="low").splitlines()[-1])

    def test_chained_merges_need_one_full_review_with_resolves(self):
        self.scope()
        self.record("finding", self.head, "--finding-class", "hang", result="findings")
        old, first_base, first_merge = self.merge_update(True)
        self.record("first-merge", first_merge, "--merge-from", f"{self.base}..{old}", base=first_base)
        _, base, merge = self.merge_update(False, old_head=first_merge, old_base=first_base, upstream="second")
        self.record("second-merge", merge, "--merge-from", f"{first_base}..{first_merge}", base=base)
        head = self.empty_commit()
        self.select_target(base, head)
        held = self.record("empty", head, "--delta-from", merge, "--resolves", "finding", base=base, rc=1)
        self.delta_hold(held, merge, head, "finding", self.full_command(base, head, "finding"))
        self.follow(held.split("with a full review: ")[-1].strip(), "full")
        self.assertEqual("action: land now", self.land(risk="low").splitlines()[-1])

    def test_missing_merge_resolution_is_recorded_before_full_review(self):
        self.scope()
        self.record("finding", self.head, result="regression")
        old, base, merge = self.merge_update(True)
        self.record("merge-predecessor", merge, base=base)
        head = self.empty_commit()
        self.select_target(base, head)
        self.assertIn("outside review", self.record("unverified", head, "--resolves", "finding", base=base, rc=1))
        held = self.record("empty", head, "--delta-from", merge, "--resolves", "finding", base=base, rc=1)
        action = held.splitlines()[-1]
        show, record = action.split("review the merge resolution with ", 1)[1].split("; record with ")
        merge_command, full = record.split("; then verify the fixes with a full review: ")
        self.assertIn(f"--head {merge} --merge-from {self.base}..{old}", merge_command)
        self.assertEqual(self.full_command(base, head, "finding"), full)
        diff = subprocess.run(shlex.split(show), env=self.env, capture_output=True, text=True, check=True)
        self.assertIn("EVIL", diff.stdout)
        self.follow(merge_command, "merge-review")
        self.follow(full, "full")
        self.assertEqual("action: land now", self.land(risk="low").splitlines()[-1])

    def test_landing_delta_action_reviews_full_range_when_no_patch_can_match(self):
        self.git("reset", "--hard", self.base)
        prior = self.empty_commit()
        self.record("finding", prior, result="findings")
        self.git("commit", "--allow-empty", "-qm", "next metadata")
        head = self.git("rev-parse", "HEAD")
        self.select_target(self.base, head)
        self.record("empty", head, "--delta-from", prior)
        action = self.land(risk="low", rc=3).splitlines()[-1]
        full = self.full_command(self.base, head, "finding")
        self.assertEqual(f"action: hold landing; delta {prior}..{head} is empty; cannot resolve finding from this delta; "
                         f"verify the fixes with a full review: {full}", action)
        self.follow(action.split("with a full review: ")[1], "full")
        self.assertEqual("action: land now", self.land(risk="low").splitlines()[-1])

    def test_landing_policy_can_make_a_follow_up_block_an_empty_resolution(self):
        self.policy.write_text('- Repo-name: example\n- Review-options: {"block_followups_before_cap": true}\n')
        self.scope()
        prior = self.head
        self.record("follow-up", prior, "--finding-class", "follow-up", result="findings")
        head = self.empty_commit()
        held = self.record("empty", head, "--delta-from", prior, "--resolves", "follow-up", rc=1)
        self.delta_hold(held, prior, head, "follow-up", self.full_command(self.base, head, "follow-up"))

    def test_action_can_record_two_missing_merge_links_in_order(self):
        self.scope()
        self.record("finding", self.head, "--finding-class", "other", result="findings")
        old, first_base, first_merge = self.merge_update(True)
        _, base, merge = self.merge_update(False, old_head=first_merge, old_base=first_base, upstream="second")
        self.record("predecessor", merge, base=base)
        head = self.empty_commit()
        self.select_target(base, head)
        action = self.record("empty", head, "--delta-from", merge, "--resolves", "finding",
                             base=base, rc=1).splitlines()[-1]
        first, second, full = action.split("; then ")
        for step, run, source, destination in (
            (first, "first-merge", f"{self.base}..{old}", first_merge),
            (second, "second-merge", f"{first_base}..{first_merge}", merge),
        ):
            command = step.split("; record with ")[1]
            self.assertIn(f"--head {destination} --merge-from {source}", command)
            self.follow(command, run)
        self.assertEqual("verify the fixes with a full review: " + self.full_command(base, head, "finding"), full)
        self.follow(full.split("with a full review: ")[1], "full")
        self.assertEqual("action: land now", self.land(risk="low").splitlines()[-1])
