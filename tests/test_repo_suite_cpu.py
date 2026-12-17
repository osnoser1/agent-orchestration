"""The suite CPU advisory is visible in compact and full checks."""

import json
from pathlib import Path
import unittest

from tests._isolation import isolate_module
from tests.test_repo import fixture_dir, repo

setUpModule = isolate_module


class TestSuiteCpu(unittest.TestCase):
    def test_check_estimates_changed_methods_and_warns_without_failing(self):
        root = fixture_dir(self)
        rel = "tests/test_sample.py"
        repo._write(root, rel, "class Sample:\n    def test_existing(self): return 1\n"
                    "    def test_unchanged(self): return 0\n    def test_deleted(self): return 0\n")
        repo._write(root, "tools/suite-weights.json", json.dumps({
            "test_sample.Sample.test_existing": 2.5, "test_sample.Sample.test_unchanged": 15,
            "test_sample.Sample.test_deleted": 4,
        }))
        settings = Path(root, "tools/versions.json")
        policy = json.loads(settings.read_text())
        policy.update(suite_cpu={"warning_seconds": 3}, unit_shards={"unweighted_test_seconds": 1})
        settings.write_text(json.dumps(policy))
        repo._git_repo(root)
        repo._write(root, rel, "class Sample:\n    def test_existing(self): return 2\n"
                    "    def test_unchanged(self): return 0  # comment only\n")
        repo._write(root, "tests/test_new.py", "class New:\n    async def test_new(self): pass\n")
        for full in (False, True):
            with self.subTest(full=full):
                lines = []
                self.assertEqual(repo.cmd_check(root, "HEAD", out=lines.append, full=full), 0)
                self.assertIn(
                    "suite-cpu: +3.5 s (2 new/changed tests; heaviest: test_sample.Sample.test_existing 2.5 s, "
                    "test_new.New.test_new 1.0 s; 1 unweighted at the unit-shard default)", lines,
                )
                warning = next(line for line in lines if line.startswith("warning: suite-cpu:"))
                self.assertIn("share a fixture or subprocess across cases, run in-process, or merge cases", warning)
                self.assertTrue(lines[-1].startswith("ok:"))
        policy["suite_cpu"]["warning_seconds"] = 3.5
        settings.write_text(json.dumps(policy))
        lines = []
        self.assertEqual(repo.cmd_check(root, "HEAD", out=lines.append), 0)
        self.assertFalse(any(line.startswith("warning: suite-cpu:") for line in lines))
