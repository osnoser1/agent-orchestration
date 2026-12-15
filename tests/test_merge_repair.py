"""A merge-only repair consumes one immutable attempt after the cap."""

import json
from pathlib import Path
import subprocess
import unittest

from tests._isolation import isolate_module
from tests import test_cap_update
from tests.test_land_receipts import ReceiptFixture

setUpModule = isolate_module


class MergeRepair(ReceiptFixture, unittest.TestCase):
    merge_update = test_cap_update.CapUpdate.merge_update
    pin_review = test_cap_update.CapUpdate.pin_review
    prepare_update = test_cap_update.CapUpdate.prepare_update
    bind_update = test_cap_update.CapUpdate.bind_update

    def reserve(self, rc=0, trigger="queue:123"):
        return self.cli("review-round", "--cap", "--merge-repair", "--repo-dir", str(self.checkout),
                        "--ref", self.ref, *self.range, "--evidence", trigger, "--evidence", "adapt test", rc=rc)

    def test_binding_survives_checkout_and_return(self):
        self.pin_review()
        _, base, head = self.merge_update(False, evil=True)
        out = self.reserve()
        self.assertIn("review-check.txt", out)
        self.assertNotIn("upstream-", out)
        first, review, land = self.prepare_update("first")
        second, _, _ = self.prepare_update("second")
        self.cli(*first)
        self.git("checkout", "--detach", base)
        waiting = self.cli("land-check", "--repo", str(self.checkout), "--ref", self.ref, "--risk", "low", rc=3)
        self.assertIn("--head " + head, waiting)
        self.assertNotIn("--close-and-redesign", waiting)
        self.git("checkout", "--detach", self.head)
        self.assertIn("--selection", self.cli("review-round", "--cap", "--repo-dir", str(self.checkout),
                                               "--ref", self.ref))
        self.git("checkout", "--detach", head)
        self.assertIn(first[first.index("--selection") + 1], self.cli(*second, rc=3))
        self.assertIn("review-check.txt", self.land(rc=3))
        self.assertIn("--cap", self.record("second", head, base=base, rc=1))
        observation = self.root / first[first.index("--observed") + 1]
        observation.write_text(json.dumps(dict(json.loads(observation.read_text()), run="replacement")))
        self.assertNotIn("dispatch verified", self.cli(*first, rc=1))
        (self.root / review[review.index("--from-report") + 1]).write_text("VERDICT: clean\n")
        self.cli(*review)
        self.assertIn("land now", self.cli(*land))
        self.merge_update(True, old_head=head, old_base=base)
        self.assertIn("--close-and-redesign", self.reserve(rc=3))

    def test_nonblocking_last_round_and_policy(self):
        self.scope()
        self.review_limit(1)
        self.record("initial", self.head, "--finding-class", "follow-up", result="findings")
        self.merge_update(True)
        assets = Path(self.env["AGENT_ORCHESTRATION_ASSETS"])
        assets.write_text("preferences: {review: {max_rounds: 1, merge_repair: never}}\n")
        self.policy.write_text('- Repo-name: example\n- Review-options: {"merge_repair": "once"}\n')
        self.reserve()
        review, land = self.bind_update()
        self.cli(*review)
        self.assertIn("land now", self.cli(*land))

    def test_reject_unmerged_or_wrong_base_and_red_source(self):
        self.pin_review()
        self.assertIn("land-check", self.reserve())
        self.merge_update(True)
        self.git("update-ref", "refs/remotes/origin/main", self.base)
        plain = self.cli("review-round", "--cap", "--repo-dir", str(self.checkout), "--ref", self.ref, *self.range, rc=3)
        self.assertEqual(self.reserve(rc=3).splitlines()[-1], plain.splitlines()[-1])
        self.git("update-ref", "refs/remotes/origin/main", self.range[1])
        rows = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        source = next(row for row in rows if row.get("cap_decision"))
        for field, value in (("red_ci", True), ("patch_id", "stale"), ("cap_decision", "close-and-redesign")):
            with self.subTest(field=field):
                self.ledger.write_text("".join(json.dumps({**row, field: value} if row is source else row) + "\n"
                                               for row in rows))
                if field == "cap_decision":
                    self.assertIn("close or park", self.reserve())
                else:
                    self.assertIn("--close-and-redesign", self.reserve(rc=3))

    def advance_main(self, queue=True):
        policy = self.policy.read_text() + ("- Merge-queue: on\n" if queue else "")
        head = self.git("rev-parse", "HEAD")
        self.policy.unlink()
        self.git("checkout", "-q", "--detach", "refs/remotes/origin/main")
        (self.checkout / "later.txt").write_text("unrelated\n")
        self.policy.parent.mkdir(exist_ok=True)
        self.policy.write_text(policy)
        self.git("add", "later.txt", ".agents/orchestration.md")
        self.git("commit", "-qm", "unrelated main commit")
        self.git("update-ref", "refs/remotes/origin/main", self.git("rev-parse", "HEAD"))
        self.git("checkout", "-q", "--detach", head)
        self.policy.parent.mkdir(exist_ok=True)
        self.policy.write_text(policy)

    def reviewed_repair(self):
        self.merge_update(True)
        self.reserve(trigger="conflict:1")
        review, land = self.bind_update()
        self.cli(*review)
        return land

    def test_clean_repair_survives_moved_main(self):
        self.pin_review()
        land = self.reviewed_repair()
        self.advance_main()
        self.assertIn("use the queue commands above", self.cli(*land))

    def test_last_round_repair_survives_moved_main(self):
        self.scope()
        self.review_limit(1)
        self.record("initial", self.head, "--finding-class", "follow-up", result="findings")
        land = self.reviewed_repair()
        self.advance_main()
        self.assertIn("use the queue commands above", self.cli(*land))

    def test_strict_target_does_not_rebase_repair(self):
        self.pin_review()
        land = self.reviewed_repair()
        self.advance_main(queue=False)
        out = self.cli(*land, rc=3)
        self.assertIn("one allowed repair", out)
        self.assertNotIn("rebase --onto", out)

    def test_conflict_trigger_requires_a_conflict(self):
        self.pin_review()
        self.merge_update(False, evil=True)
        before = self.ledger.read_bytes()
        self.assertIn("no conflict", self.reserve(rc=3, trigger="conflict:1"))
        self.assertEqual(before, self.ledger.read_bytes())
        self.assertIn("repair files", self.reserve(trigger="merge-group:1"))

    def test_empty_delta_keeps_updated_range_review(self):
        self.pin_review()
        self.merge_update(False)
        self.assertIn("select --role reviewer --final-review", self.reserve(rc=3))

    def test_never_keeps_last_round_route(self):
        self.scope()
        self.review_limit(1)
        self.record("initial", self.head, "--finding-class", "follow-up", result="findings")
        self.merge_update(True)
        self.policy.write_text('- Repo-name: example\n- Review-options: {"merge_repair": "never"}\n')
        self.assertIn("select --final-review", self.reserve())
        self.assertNotIn('"merge-repair"', self.ledger.read_text())

    def test_followup_only_repair_verdict(self):
        self.pin_review()
        self.merge_update(True)
        self.reserve()
        review, land = self.bind_update()
        (self.root / review[review.index("--from-report") + 1]).write_text("VERDICT: findings\nFINDINGS: follow-up=1\n")
        self.assertIn("land-check", self.cli(*review))
        self.assertIn("land now", self.cli(*land))

    def test_remote_reviewer_recreates_merge_tree(self):
        self.pin_review()
        self.merge_update(True)
        (self.checkout / "fix.txt").write_text("later fix\n")
        self.git("add", "fix.txt")
        self.git("commit", "-qm", "linear fix")
        self.range[-1] = self.git("rev-parse", "HEAD")
        out = self.reserve()
        clone = self.root / "reviewer"
        self.git("clone", "--no-local", "--quiet", str(self.checkout), str(clone))
        command = out.partition("Review only the mechanical repair with ")[2].partition(". Block")[0]
        self.assertNotIn(str(self.checkout), command)
        result = subprocess.run(["sh", "-ec", command], cwd=clone, env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("index.txt", result.stdout)
        self.assertIn("fix.txt", result.stdout)
