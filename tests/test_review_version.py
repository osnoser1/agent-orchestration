"""Version observations and ordinary accounting use independent evidence."""

import argparse
import json
import os
import shlex
import shutil
import unittest
from unittest.mock import patch

from tests._isolation import isolate_module
from tests._orch_test_support import orch
from tests.test_behaviour import behaviour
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
    def test_old_git_replays_without_changing_the_checkout(self):
        self.record("first", self.head)
        base, fixed = behaviour.fixture_rebase(self.checkout, self.env, self.base, self.head)
        rebased = self.git("rev-parse", fixed + "^")
        index = self.git("write-tree")
        ledger = self.ledger.read_bytes()
        shim = self.root / "git"
        real = shlex.quote(shutil.which("git"))
        self.env["PATH"] = str(self.root) + os.pathsep + self.env.get("PATH", os.environ["PATH"])
        # Git 2.38 lacks merge-tree --merge-base; Git 2.37 also lacks merge-tree --write-tree and patch-id --verbatim.
        for run, missing, rounds in (("old", "*merge-tree*--merge-base=*", 1),
                                     ("older", "*merge-tree*--write-tree*|*patch-id*--verbatim*", 2)):
            shim.write_text(f'#!/bin/sh\ncase "$*" in {missing}) exit 129;; esac\nexec {real} "$@"\n')
            shim.chmod(0o755)
            self.ledger.write_bytes(ledger)
            with self.subTest(run=run):
                output = self.record(run, rebased, base=base)
                self.assertIn(f"round: {rounds}/3", output)
                self.assertEqual("patch identity needs Git 2.39 or later" in output, rounds == 2)
                self.assertNotIn("Follow the recovery steps", output)
                self.assertEqual(self.git("write-tree"), index)
                self.assertEqual(self.git("rev-parse", "HEAD"), fixed)

    def test_old_git_keeps_main_handling_at_the_cap(self):
        self.review_limit(1)
        self.scope()
        self.record("first", self.head, result="findings")
        fixed = self.advance("post-cap fix")
        shim = self.root / "git"
        shim.write_text(f'#!/bin/sh\ncase "$*" in *patch-id*--verbatim*) exit 129;; esac\nexec {shlex.quote(shutil.which("git"))} "$@"\n')
        shim.chmod(0o755)
        self.env["PATH"] = str(self.root) + os.pathsep + self.env.get("PATH", os.environ["PATH"])
        repo = ("--repo-dir", str(self.checkout), "--ref", self.ref)
        # A report past the spent rounds and the final review keep main's silent patch identity.
        outputs = [self.record("late", fixed, rc=1)]
        self.cli("review-round", "--cap", *repo, "--base", self.base, "--head", fixed)
        self.cli("dispatch-check", "--repo-dir", str(self.checkout), "--final-review", "--role", "reviewer",
                 "--expected", "pool-b:engine-b@high", "--worker-run", "final", "--ref", self.ref)
        outputs.append(self.record("final", fixed))
        self.assertIn("land-check", outputs[-1])
        for output in outputs:
            self.assertNotIn("patch identity needs Git 2.39", output)
            self.assertNotIn("counted as a new round", output)

    def test_temporary_index_distinguishes_same_file_merge_from_conflict(self):
        path = self.checkout / "index.txt"

        def commit(text):
            path.write_text(text)
            self.git("commit", "-qam", "edit")
            return self.git("rev-parse", "HEAD")

        original = "a\nb\nc\nd\ne\nf\n"
        base = commit(original)
        old = version.Span(None, base, commit("x" + original), None)
        for change, expected in ((original + "y\n", True), ("z" + original, False)):
            self.git("checkout", "-q", "--detach", base)
            tip = commit(change)
            commit("x" + change)
            tree = self.git("write-tree")
            new = version.Span(None, tip, None, tree)
            self.assertIs(version._index_replay(self.checkout, old, new), expected)
            self.assertEqual(self.git("write-tree"), tree)
            self.assertEqual(path.read_text(), "x" + change)
            self.assertFalse((self.checkout / ".git/AUTO_MERGE").exists())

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
        self.assertIn("counted as a new round", output)
        self.assertIn("counts are not recomputed", output)
        self.assertNotIn("retry the full review", output)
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

    def test_another_repository_cap_keeps_the_current_head_hold(self):
        self.ref = "forge.example/team/example#7"
        self.git("remote", "set-url", "origin", "https://forge.example/fork/example.git")
        self.range = []
        self.scope()
        self.record("bound", self.head)
        with self.ledger.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"ts": "2026-01-01T00:00:00+00:00", "event": "review-cap", "repo": "other",
                                     "ref": "PR-7", "decision": "final-review"}) + "\n")
        for options, rc in (((), 3), (("--plan",), 0)):
            with self.subTest(options=options):
                output = self.land(*options, rc=rc)
                self.assertIn("--head omitted", output)
                self.assertNotIn("land now", output)
        # Without reviews of its own and with the target already at HEAD, the hold still asks for the PR head.
        self.ledger.write_text(json.dumps({"ts": "2026-01-01T00:00:00+00:00", "event": "review-cap", "repo": "other",
                                           "ref": "PR-7", "decision": "final-review"}) + "\n", encoding="utf-8")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        for options, rc in (((), 3), (("--plan",), 0)):
            with self.subTest(options=options, target="HEAD"):
                output = self.land(*options, rc=rc)
                self.assertIn("--head omitted", output)
                self.assertIn("REVIEW_HEAD", output)

    def test_unresolved_ledger_repository_keeps_main_cap_order(self):
        # No Repo-name and a suspicious checkout and remote name: main keeps the cap in force (#1042 review r3).
        policy, cap = orch._sibling_module("orch_landing_policy"), orch._sibling_module("orch_review_cap")
        self.ledger.write_text(json.dumps({"ts": "2026-01-01T00:00:00+00:00", "event": "review-cap", "repo": "other",
                                           "ref": "PR-41", "decision": "final-review"}) + "\n", encoding="utf-8")
        a = argparse.Namespace(ledger=str(self.ledger), ref="PR-41", repo_name=None, _manual_review_ledger=None)
        with patch.object(cap, "landing_may_cap", return_value=True), \
                patch.object(policy, "_landing_repo_identity", return_value=(None, None)), \
                patch.object(policy, "_ledger_repo", return_value=None), \
                patch.object(orch, "_load_repo_policy", return_value={"parsed": {}}), \
                patch.object(cap, "landing_capped", return_value=False) as capped:
            self.assertTrue(policy._cap_applies(orch, a, None, {}, str(self.checkout),
                                                argparse.Namespace(error=None, policy={}), self.head))
        capped.assert_not_called()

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
