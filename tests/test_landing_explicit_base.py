"""Validate explicit review bases against the fetched target."""

import shlex
import subprocess
import unittest

from tests._isolation import isolate_module, run_cli
from tests.test_behaviour import SKILL
from tests.test_land_receipts import ReceiptFixture

setUpModule = isolate_module


class ExplicitLandingBase(ReceiptFixture, unittest.TestCase):
    def test_explicit_base_ahead_holds_until_the_target_is_fetched(self):
        self.base = self.head
        current = self.advance("Follow-up")
        self.record("follow-up", current)
        held = self.land(risk="low", rc=3)
        self.assertIn("ancestor of the fetched tip", held)
        retry = held.split(", then run ")[-1].strip()
        merge_base = shlex.join(["git", "-C", str(self.checkout), "merge-base", "origin/main", current])
        self.assertEqual(retry, f"orch.py land-check --ref {self.ref} --risk low --repo {self.checkout} "
                                f"--head {current} --catalog {self.catalog} --base \"$({merge_base})\"")
        self.git("update-ref", "refs/remotes/origin/main", self.base)
        self.assertIn("action: land now", self.land(risk="low"))

    def test_printed_fetch_and_retry_reach_full_review_with_unchanged_tip(self):
        tip, parent = self.base, self.head
        self.record("r1", parent, "--finding-class", "regression-vs-base", result="findings")
        self.base = parent
        head = self.advance("Follow-up")
        self.record("follow-up", head, "--finding-class", "follow-up")
        upstream = self.root / "upstream.git"
        subprocess.run(["git", "init", "-q", "--bare", str(upstream)], env=self.env, check=True)
        self.git("push", "-q", str(upstream), f"{tip}:refs/heads/main")
        self.git("remote", "set-url", "origin", str(upstream))
        for mode, rc in (((), 3), (("--plan",), 1)):
            with self.subTest(mode=mode):
                held = self.land(*mode, risk="low", rc=rc)
                fetch, retry = held.strip().split("; run ")[-1].split(", then run ")
                self.assertEqual(shlex.split(fetch), ["git", "-C", str(self.checkout), "fetch", "origin", "main"])
                subprocess.run(shlex.split(fetch), cwd=self.root, env=self.env, check=True, capture_output=True)
                self.assertEqual(self.git("rev-parse", "refs/remotes/origin/main"), tip)
                retry, merge_base = retry.split(' --base "$(')
                merge_base = subprocess.run(shlex.split(merge_base.removesuffix(')"')), cwd=self.root, env=self.env,
                                            check=True, capture_output=True, text=True).stdout.strip()
                self.assertEqual(merge_base, tip)
                args = shlex.split(retry)
                self.assertEqual(args.count("--plan"), len(mode))
                self.assertNotIn("--base", args)
                args += ["--base", merge_base]
                replay = run_cli(SKILL / "scripts/orch.py", *args[1:], cwd=self.root, env=self.env,
                                 capture_output=True, text=True)
                self.assertEqual(replay.returncode, 0 if mode else 3, replay.stdout + replay.stderr)
                result = replay.stdout
                self.assertIn("orch.py review-round", result)
                self.assertIn(f"--base {tip} --head {head}", result)
                self.assertNotIn("action: land now", result)

    def test_divergent_explicit_base_holds_even_with_an_exact_review(self):
        self.git("checkout", "-q", "--detach", self.base)
        self.git("commit", "--allow-empty", "-qm", "Divergent target")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.git("checkout", "-q", "--detach", self.head)
        self.base = self.head
        current = self.advance("Follow-up")
        self.record("review", current)
        self.assertIn("ancestor of the fetched tip", self.land(rc=3))
