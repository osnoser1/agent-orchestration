"""Merged-result evidence when another green change lands first."""

import json
import subprocess
import unittest

from tests._landing_adapter_fixture import LandingAdapterFixture
from tests._isolation import isolate_module

setUpModule = isolate_module


class LandingStaleBase(LandingAdapterFixture, unittest.TestCase):
    def test_two_green_changes_can_fail_together(self):
        # Each branch passes alone; combining the first branch's guard and the
        # second branch's reader makes the repository check fail.
        def check(tree):
            def has(path):
                return subprocess.run(["git", "-C", str(self.checkout), "cat-file", "-e", f"{tree}:{path}"],
                                      capture_output=True, check=False).returncode == 0
            return not (has("guard") and has("reader"))

        self.git("checkout", "--quiet", "--detach", self.base)
        (self.checkout / "guard").write_text("reject-reader\n")
        self.git("add", "guard")
        self.git("commit", "--quiet", "-m", "first green change")
        first = self.git("rev-parse", "HEAD")
        self.git("checkout", "--quiet", "--detach", self.head)
        (self.checkout / "reader").write_text("strict-reader\n")
        self.git("add", "reader")
        self.git("commit", "--quiet", "-m", "second green change")
        self.head = self.git("rev-parse", "HEAD")
        self.range = ["--base", self.base, "--head", self.head]
        self.scope()
        self.review("second", "pool-b", "engine-b")
        self.assertTrue(check(first))
        self.assertTrue(check(self.head))
        self.set_forge(head=self.head, base=self.base)
        self.assertIn("pass the receipt", self.prepare())
        self.set_base_policy(self.base_policy(), tree=first)
        tree = self.git("merge-tree", "--write-tree", self.target["base"], self.head)
        self.assertFalse(check(tree))
        result = self.prepare(rc=3)
        self.assertIn("merge --no-edit --no-ff", result)
        self.assertIn(self.target["base"], result)
        self.assertIn("land-check", result)

    def test_queue_policy_accepts_stale_base(self):
        self.set_base_policy(self.base_policy() + "- Merge-queue: on\n")
        self.assertIn("pass the receipt", self.prepare())
        self.assertIn("hold landing", self.execute("merge", rc=3))

    def test_merged_result_check_runs_on_the_combined_tree(self):
        self.set_base_policy(self.base_policy() + '- Merged-result check: ["python3", "check.py"]\n')
        self.git("checkout", "--quiet", "--detach", self.base)
        (self.checkout / "check.py").write_text("from pathlib import Path\nraise SystemExit(Path('reader').exists())\n")
        self.git("add", "check.py")
        self.git("commit", "--quiet", "-m", "add check")
        tip = self.git("rev-parse", "HEAD")
        self.git("checkout", "--quiet", "--detach", self.head)
        (self.checkout / "reader").write_text("reader\n")
        self.git("add", "reader")
        self.git("commit", "--quiet", "-m", "add reader")
        self.head = self.git("rev-parse", "HEAD")
        self.range = ["--base", self.base, "--head", self.head]
        self.scope()
        self.review("reader", "pool-b", "engine-b")
        self.set_base_policy(self.base_policy(), tree=tip)
        self.set_forge(base=self.target["base"], head=self.head)
        self.assertIn("merge --no-edit --no-ff", self.prepare(rc=3))

    def test_passing_merged_result_check_allows_receipt(self):
        self.set_base_policy(self.base_policy() + '- Merged-result check: ["python3", "-c", "pass"]\n')
        self.assertIn("pass the receipt", self.prepare())

    def test_explicit_review_base_does_not_hide_advanced_remote_tip(self):
        self.set_base_policy(self.base_policy())
        self.git("update-ref", "refs/remotes/origin/main", self.target["base"])
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        result = self.cli("land-check", "--repo", str(self.checkout), "--ref", self.ref,
                          "--risk", "high", "--base", self.base, "--head", self.head, rc=3)
        self.assertIn("merge --no-edit --no-ff", result)
        self.assertIn(self.target["base"], result)

    def test_explicit_review_base_without_target_tip_holds(self):
        self.git("symbolic-ref", "--delete", "refs/remotes/origin/HEAD")
        result = self.cli("land-check", "--repo", str(self.checkout), "--ref", self.ref,
                          "--risk", "high", "--base", self.base, "--head", self.head, rc=3)
        self.assertIn("remote set-head origin --auto", result)
        self.assertIn("pass the receipt", self.prepare())

    def test_tip_as_review_base_does_not_hide_stale_head(self):
        self.policy.write_text("- Repo-name: example\n")
        self.git("commit", "-am", "Use the default review policy")
        self.head = self.git("rev-parse", "HEAD")
        tip = self.set_base_policy(self.policy.read_text())
        self.git("update-ref", "refs/remotes/origin/main", tip)
        self.assertEqual(self.git("merge-base", tip, self.head), self.base)
        self.ref = "PR-2"
        self.record("review-on-tip", self.head, base=tip, reviewer=None)
        result = self.cli("land-check", "--repo", str(self.checkout), "--ref", self.ref,
                          "--risk", "low", "--base", tip, "--head", self.head, rc=3)
        self.assertIn("merge --no-edit --no-ff", result)
        self.assertIn("git fetch", result)

    def test_merged_result_check_drops_unlisted_environment(self):
        self.env["MERGED_RESULT_TEST_SECRET"] = "synthetic"
        self.env["MERGED_RESULT_TEST_OPTION"] = "opt-in"
        policy = self.base_policy()
        for allowed in (False, True):
            with self.subTest(allowed=allowed):
                command = [
                    "python3", "-c",
                    "import os; from pathlib import Path; "
                    "assert 'MERGED_RESULT_TEST_SECRET' not in os.environ; "
                    f"assert os.getenv('MERGED_RESULT_TEST_OPTION') == {'opt-in' if allowed else None!r}; "
                    "assert Path(os.environ['HOME']).parent == Path.cwd().parent; "
                    "assert Path(os.environ['TMPDIR']).parent == Path.cwd().parent",
                ]
                opt_in = '- Merged-result env: ["MERGED_RESULT_TEST_OPTION"]\n' if allowed else ""
                self.set_base_policy(policy + f"- Merged-result check: {json.dumps(command)}\n" + opt_in)
                self.assertIn("pass the receipt", self.prepare())
