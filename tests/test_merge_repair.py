"""A merge-only repair consumes one immutable attempt after the cap."""

import json
from pathlib import Path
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

    def reserve(self, rc=0):
        return self.cli("review-round", "--cap", "--merge-repair", "--repo-dir", str(self.checkout),
                        "--ref", self.ref, *self.range, "--evidence", "queue:123", "--evidence", "adapt test", rc=rc)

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
        self.assertIn("--close-and-redesign", self.reserve(rc=3))
        self.policy.write_text('- Repo-name: example\n- Review-options: {"merge_repair": "once"}\n')
        self.reserve()
        review, land = self.bind_update()
        self.cli(*review)
        self.assertIn("land now", self.cli(*land))

    def test_reject_unmerged_or_wrong_base_and_red_source(self):
        self.pin_review()
        self.assertIn("--close-and-redesign", self.reserve(rc=3))
        self.merge_update(True)
        self.git("update-ref", "refs/remotes/origin/main", self.base)
        self.assertIn("fetch origin", self.reserve(rc=3))
        self.git("update-ref", "refs/remotes/origin/main", self.range[1])
        rows = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        source = next(row for row in rows if row.get("cap_decision"))
        for field, value in (("red_ci", True), ("patch_id", "stale"), ("cap_decision", "close-and-redesign")):
            with self.subTest(field=field):
                self.ledger.write_text("".join(json.dumps({**row, field: value} if row is source else row) + "\n"
                                               for row in rows))
                self.assertIn("--close-and-redesign", self.reserve(rc=3))
