"""Version observations and ordinary accounting use independent evidence."""

import argparse
import json
import unittest
from unittest.mock import patch

from tests._isolation import isolate_module
from tests._orch_test_support import orch
from tests.test_land_receipts import ReceiptFixture

setUpModule = isolate_module
version = orch._sibling_module("orch_review_version")
target = orch._sibling_module("orch_gate_target")


class VersionFacts(unittest.TestCase):
    def test_content_does_not_decide_commit_pairing(self):
        exact = version.Comparison(True, True, True, None)
        same_tree = version.Comparison(True, False, True, True)
        moved = version.Comparison(False, False, False, True)
        for facts, expected in (
            (exact, "identical"),
            (exact._replace(missing="tree"), "unknown"),
            (same_tree, "identical"),
            (same_tree._replace(same_tree=False), "patch-changed"),
            (same_tree._replace(same_patch=None), "unknown"),
            (moved, "unknown"),
            (moved._replace(replay=False), "patch-changed"),
            (moved._replace(replay=True, same_patch=False), "base-update-preserving-patch"),
        ):
            for paired in (None, False, True):
                with self.subTest(facts=facts, paired=paired):
                    self.assertEqual(version.classify_change(facts._replace(paired=paired)), expected)

    def test_ambiguous_merge_base_is_distinct_from_failure(self):
        with patch.object(orch, "_git", return_value=(0, "a" * 40 + "\n" + "b" * 40 + "\n")):
            self.assertEqual(version.common_base(orch, ".", "S", "H"), (None, "multiple merge bases"))
        with patch.object(orch, "_git", return_value=(128, "bad object")):
            self.assertEqual(version.common_base(orch, ".", "S", "H"), (None, "unavailable merge base"))


class OrdinaryRecording(ReceiptFixture, unittest.TestCase):
    def test_missing_object_is_charged_even_after_the_object_returns(self):
        self.record("first", self.head)
        old = self.head
        self.git("commit", "--amend", "-qm", "metadata only")
        amended = self.git("rev-parse", "HEAD")
        obj = self.checkout / ".git/objects" / old[:2] / old[2:]
        backup = obj.rename(self.root / "saved")
        output = self.record("second", amended)
        self.assertIn("round: 2/3", output)
        self.assertIn(old, output)
        backup.rename(obj)
        self.assertIn("round: 2/3", self.record("third", amended))
        self.assertIn("2/3", self.cli("review-round", "--cap", "--repo-dir", str(self.checkout), "--ref", self.ref, rc=3))

    def test_failed_replay_never_grants_credit_or_invalidates_a_new_report(self):
        old = dict(head=self.head, base=self.base, patch_id="same")
        new = version.Span(self.head, self.head, self.head, self.git("rev-parse", "HEAD^{tree}"))
        for error in (OSError(), UnicodeError(), RuntimeError()):
            with patch.object(version, "_replay", side_effect=error):
                result = version.compare_versions(orch, self.checkout, old, new, "same")
                self.assertEqual(version.classify_change(result), "unknown")
                self.assertTrue(result.same_patch)

    def test_empty_patch_is_distinct_from_failed_read(self):
        pair = orch._sibling_module("orch_review_range_evidence").patch_pair
        self.assertEqual(pair(self.checkout, self.head, self.head), ())
        self.assertIsNone(pair(self.checkout, "f" * 40, self.head))

    def test_manual_forge_item_needs_a_bound_or_supplied_head(self):
        self.ref = "forge.example/team/example#7"
        self.git("remote", "set-url", "origin", "https://forge.example/team/example.git")
        self.range = []
        self.assertIn("--head", self.land(rc=3))
        self.scope()
        self.record("bound", self.head)
        self.assertIn("land now", self.land())
        self.git("checkout", "--detach", self.base)
        self.assertIn("--head", self.land(rc=3))
        self.assertIn("land now", self.land("--head", self.head))

    def test_snapshot_and_manual_observations_do_not_share_a_cache(self):
        ref = "forge.example/team/example#7"
        self.git("remote", "set-url", "origin", "https://forge.example/team/example.git")
        state = self.root / "forge.json"
        state.write_text(json.dumps(dict(target=ref, repo=ref.split("#")[0], head=self.head, base=self.base,
                                         base_ref="main", checks=[])))
        args = argparse.Namespace(head=None, ref=ref, base=self.base, forge_state=str(state))
        with patch.object(version, "common_base", wraps=version.common_base) as read:
            first = target.gather(orch, args, str(self.checkout), {})
            self.assertEqual((first.head, first.span.base), (self.head, self.base))
            self.assertEqual(read.call_count, 1)
            args.forge_state, args.head = None, self.head
            target.gather(orch, args, str(self.checkout), {})
            self.assertEqual(read.call_count, 2)
