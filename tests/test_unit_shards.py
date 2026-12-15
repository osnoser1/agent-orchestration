"""PR unit selection uses the same partition as the profiled suite."""

import contextlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tests._isolation import isolate_module
from tools import performance, unit_shards

setUpModule = isolate_module


class UnitShards(unittest.TestCase):
    ids = ["test_alpha.Alpha.test_first", "test_beta.Beta.test_second"]
    weights = {ids[0]: 2, ids[1]: 1}

    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.write("tools/suite-weights.json", json.dumps(self.weights))
        self.write("tools/sample.py", "from . import leaf\n")
        self.write("tools/leaf.py", "")
        self.write("tests/test_alpha.py", "from tools import sample\n")
        self.write("tests/test_beta.py", "")
        self.sources = {str(path.relative_to(self.root)) for path in self.root.rglob("*.py")}

    def write(self, path, data):
        target = self.root / path
        target.parent.mkdir(exist_ok=True, parents=True)
        target.write_text(data, encoding="utf-8")

    def selected(self, *files):
        with (patch.object(unit_shards, "git_paths", return_value=self.sources),
              patch.object(unit_shards, "discover_ids", return_value=self.ids)):
            return unit_shards.select_shards(self.root, set(files))

    def shard(self, test_id):
        assignments = performance.suite_assignments(self.weights, unit_shards.COUNT, test_ids=self.ids)
        return [unit_shards.ALL[assignments[test_id]]]

    def test_changed_test_uses_its_partition(self):
        self.assertEqual(self.selected("tests/test_beta.py"), self.shard(self.ids[1]))

    def test_changed_module_reaches_test_through_relative_import(self):
        self.assertEqual(self.selected("tools/leaf.py"), self.shard(self.ids[0]))

    def test_unmapped_code_runs_all_shards_even_with_a_changed_test(self):
        self.assertEqual(self.selected("tools/dynamic.py", "tests/test_beta.py"), unit_shards.ALL)

    def test_shared_infrastructure_runs_all_shards(self):
        for path in unit_shards.SHARED | {"tests/_isolation.py", "tests/fixtures/data.json", "tests/fixtures/sample.md"}:
            with self.subTest(path=path):
                self.assertEqual(self.selected(path), unit_shards.ALL)

    def test_docs_only_runs_no_shards(self):
        self.assertEqual(self.selected("README.md", "skills/example/references/design.md"), [])

    def test_failed_git_diff_runs_all_shards(self):
        out, err = io.StringIO(), io.StringIO()
        with (patch.object(unit_shards, "changed_unit_paths", side_effect=subprocess.CalledProcessError(1, "git")),
              contextlib.redirect_stdout(out), contextlib.redirect_stderr(err)):
            self.assertEqual(unit_shards.run_selection(self.root, "origin/main"), 0)
        self.assertEqual(json.loads(out.getvalue()), unit_shards.ALL)
        self.assertIn("shard selection failed", err.getvalue())

    def test_run_uses_the_ci_budget_and_reports_failure(self):
        with (patch.object(unit_shards, "changed_unit_paths"),
              patch.object(unit_shards, "select_shards", return_value=["2/24"]),
              patch.object(unit_shards.subprocess, "call", return_value=1) as run,
              contextlib.redirect_stdout(io.StringIO())):
            self.assertEqual(unit_shards.run_selection(self.root, "origin/main", run=True), 1)
        self.assertEqual(run.call_args.args[0][-6:], ["--suite", "--full", "--suite-seconds", "90", "--shard", "2/24"])
