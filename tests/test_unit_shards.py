"""PR unit selection uses the same partition as the profiled suite."""

import contextlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from textwrap import dedent
import unittest
from unittest.mock import patch

from tests._isolation import isolate_module
from tests._ruff import requires_ruff
from tools import performance, unit_shards

setUpModule = isolate_module
WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/validate.yml"


class ValidateMatrix(unittest.TestCase):
    def validate(self, shards, *, event="merge_group", count=26, suite="success", rules="success", fuzz=None):
        aggregate = WORKFLOW.read_text(encoding="utf-8").split("\n  validate:\n", 1)[1]
        script = dedent(aggregate.split("        run: |\n", 1)[1])
        return subprocess.run(["bash", "-e", "-c", script], capture_output=True, text=True,
                              env=dict(os.environ, AO_EVENT=event, AO_SELECTED_SHARDS=json.dumps(shards),
                                       AO_SHARD_COUNT=str(count), AO_RULES_RESULT=rules, AO_SUITE_RESULT=suite,
                                       AO_FUZZ_RESULT=fuzz if fuzz is not None else (
                                           "success" if event == "pull_request" else "skipped"),
                                       AO_SELECTION_RESULT="success",
                                       AO_PYTHON_FLOOR_RESULT="skipped" if event == "pull_request" else "success"))

    def test_validate_depends_on_both_parallel_jobs(self):
        jobs = WORKFLOW.read_text(encoding="utf-8").split("\njobs:\n", 1)[1]
        sections = dict(re.findall(r"^  ([\w-]+):\n((?:    .*\n|\n)*)", jobs, re.MULTILINE))
        for job, env in (("repo-rules-check", "AO_RULES_RESULT"), ("gate-fuzz", "AO_FUZZ_RESULT")):
            with self.subTest(job=job):
                self.assertNotIn("\n    needs:", sections[job])
                self.assertIn(job, re.search(r"needs: \[(.*)\]", sections["validate"])[1].split(", "))
                self.assertIn(f"{env}: ${{{{ needs.{job}.result }}}}", sections["validate"])
        self.assertIn("\n    if: github.event_name == 'pull_request'\n", "\n" + sections["gate-fuzz"])
        self.assertIn("if: ${{ !cancelled() }}", sections["validate"])

    def test_required_jobs_reject_failures_and_unexpected_skips(self):
        for job in ("rules", "fuzz"):
            for status in ("failure", "skipped", "cancelled", ""):
                with self.subTest(job=job, status=status):
                    result = self.validate(["2/26"], event="pull_request", **{job: status})
                    self.assertNotEqual(result.returncode, 0)
                    label = "Repository rules check" if job == "rules" else "gate fuzz"
                    self.assertIn(f"{label}: {status} (expected success)", result.stdout)
        for status in ("failure", "success", "cancelled", ""):
            with self.subTest(event="merge_group", status=status):
                result = self.validate(["1/1"], count=1, fuzz=status)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f"gate fuzz: {status} (expected skipped)", result.stdout)

    def test_full_events_require_the_complete_computed_matrix(self):
        full = [f"{i}/26" for i in range(1, 27)]
        for event in ("merge_group", "workflow_dispatch", "push"):
            with self.subTest(event=event):
                self.assertEqual(self.validate(full, event=event).returncode, 0)
                for shards in (["1/26"], full[:-1] + ["1/26"], ["1/2", "2/2"]):
                    result = self.validate(shards, event=event)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("1/26 through 26/26", result.stdout)
                    self.assertIn("python3 -I tools/repo.py unit-shards --all", result.stdout)

    def test_pr_subset_is_unique_and_matches_the_computed_count(self):
        self.assertEqual(self.validate(["2/26"], event="pull_request").returncode, 0)
        self.assertEqual(self.validate([], event="pull_request", suite="skipped").returncode, 0)
        for shards in (["2/26", "2/26"], ["1/2"], ["27/26"], {"shard": "2/26"}):
            with self.subTest(shards=shards):
                self.assertNotEqual(self.validate(shards, event="pull_request").returncode, 0)

    def test_selection_uses_no_ruff(self):
        selection = WORKFLOW.read_text(encoding="utf-8").split("\n  unit:\n", 1)[0]
        self.assertNotIn("pip install ruff", selection)

    def test_crashed_selector_yields_a_complete_fallback_plan(self):
        selection = WORKFLOW.read_text(encoding="utf-8").split("\n  unit:\n", 1)[0]
        script = dedent(selection.split("        run: |\n", 1)[1])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tools").mkdir()
            (root / "tools/repo.py").write_text("raise RuntimeError('selector crashed')\n", encoding="utf-8")
            output = root / "github-output"
            result = subprocess.run(["bash", "-e", "-c", script], cwd=root, capture_output=True, text=True,
                                    env=dict(os.environ, AO_BASE="", GITHUB_OUTPUT=str(output)))
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            values = dict(line.split("=", 1) for line in output.read_text().splitlines())
        self.assertIn("::warning::", result.stdout)
        self.assertIn("python3 -I tools/repo.py unit-shards --all", result.stdout)
        self.assertEqual(values["count"], "24")
        self.assertEqual(json.loads(values["shards"]), [f"{i}/24" for i in range(1, 25)])
        self.assertEqual(json.loads(values["ruff_free"]), [])

    def test_shards_install_ruff_unless_selection_exempts_them(self):
        unit = WORKFLOW.read_text(encoding="utf-8").split("\n  unit:\n", 1)[1].split("\n  python_floor:", 1)[0]
        self.assertIn("if: ${{ !contains(fromJSON(needs.unit_selection.outputs.ruff_free || '[]'), matrix.shard) }}\n"
                      "        run: pip install ruff==0.15.6", unit)


class RuffDependency(unittest.TestCase):
    def test_missing_ruff_fails_the_marked_test_without_running_it(self):
        class RequiresRuff(unittest.TestCase):
            @requires_ruff
            def test_lint(self):
                self.fail("test body ran")

        with patch("tests._ruff.find_ruff", return_value=None):
            result = RequiresRuff("test_lint").run()
        self.assertEqual(result.testsRun, 1)
        self.assertEqual(result.skipped, [])
        self.assertEqual(result.errors, [])
        (_, message), = result.failures
        self.assertIn("Ruff is required", message)
        self.assertNotIn("test body ran", message)


class UnitShards(unittest.TestCase):
    ids = ["test_alpha.Alpha.test_first", "test_beta.Beta.test_second"]
    weights = {ids[0]: 2, ids[1]: 1}

    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.write("tools/suite-weights.json", json.dumps(self.weights))
        self.policy(target_seconds=1, min_count=2, max_count=8)
        self.all_shards = ["1/3", "2/3", "3/3"]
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
            estimates, count = unit_shards.read_plan(self.root)
            return unit_shards.select_shards(self.root, set(files), estimates, count)

    def policy(self, **settings):
        self.write("tools/versions.json", json.dumps({"unit_shards": settings}))

    def full_matrix(self):
        out, err = io.StringIO(), io.StringIO()
        with (patch.object(unit_shards, "discover_ids", return_value=self.ids),
              contextlib.redirect_stdout(out), contextlib.redirect_stderr(err)):
            self.assertEqual(unit_shards.run_selection(self.root, None), 0)
        return json.loads(out.getvalue()), err.getvalue()

    def test_count_increases_when_weight_crosses_a_target_multiple(self):
        self.assertEqual(self.full_matrix(), (self.all_shards, ""))
        self.write("tools/suite-weights.json", json.dumps({**self.weights, self.ids[0]: 2.01}))
        self.assertEqual(self.full_matrix(), (["1/4", "2/4", "3/4", "4/4"], ""))

    def test_workflow_count_is_independent_of_the_emitted_list(self):
        out = io.StringIO()
        with (patch.object(unit_shards, "discover_ids", return_value=self.ids),
              patch.object(unit_shards, "matrix", return_value=["1/3"]),
              contextlib.redirect_stdout(out)):
            self.assertEqual(unit_shards.run_selection(self.root, None, with_count=True), 0)
        self.assertEqual(json.loads(out.getvalue()), {"count": 3, "shards": ["1/3"]})

    def test_ruff_markers_follow_the_partition_and_selected_shards(self):
        with patch.object(unit_shards, "discover_ids", return_value=self.ids):
            estimates, count = unit_shards.read_plan(self.root)
        for marked, expected in ((self.ids[0], ["2/3", "3/3"]), (self.ids[1], ["1/3", "3/3"])):
            with (self.subTest(marked=marked),
                  patch.object(unit_shards.subprocess, "check_output",
                               return_value=json.dumps([[name, name == marked] for name in self.ids]))):
                self.assertEqual(unit_shards.ruff_free_shards(self.root, estimates, count, self.all_shards), expected)
                self.assertEqual(unit_shards.ruff_free_shards(self.root, estimates, count, ["1/3"]),
                                 [shard for shard in expected if shard == "1/3"])

    def test_uncertain_ruff_detection_installs_it_on_every_selected_shard(self):
        for discovery in ([], [[self.ids[0], "no"], [self.ids[1], True]], "invalid JSON",
                          subprocess.CalledProcessError(1, "discovery")):
            with self.subTest(discovery=discovery):
                out, err = io.StringIO(), io.StringIO()
                with (patch.object(unit_shards, "discover_ids", return_value=self.ids),
                      patch.object(unit_shards.subprocess, "check_output",
                                   return_value=json.dumps(discovery) if isinstance(discovery, list) else discovery,
                                   side_effect=discovery if isinstance(discovery, Exception) else None),
                      contextlib.redirect_stdout(out), contextlib.redirect_stderr(err)):
                    self.assertEqual(unit_shards.run_selection(self.root, None, with_ruff=True), 0)
                self.assertEqual(json.loads(out.getvalue()), {"count": 3, "shards": self.all_shards, "ruff_free": []})
                self.assertIn("installing Ruff in all selected shards", err.getvalue())

    def test_missing_weights_increase_count_and_stale_weights_do_not(self):
        self.write("tools/suite-weights.json", json.dumps({**self.weights, "stale_test": 500}))
        self.assertEqual(self.full_matrix(), (self.all_shards, ""))
        self.ids = [*self.ids, "test_gamma.Gamma.test_third"]
        self.assertEqual(len(self.full_matrix()[0]), 5)
        self.policy(target_seconds=1, min_count=2, max_count=8, unweighted_test_seconds=0.25)
        self.assertEqual(len(self.full_matrix()[0]), 4)

    def test_count_respects_floor_and_cap(self):
        self.policy(target_seconds=2, min_count=4)
        self.assertEqual(self.full_matrix(), ([f"{i}/4" for i in range(1, 5)], ""))
        self.policy(target_seconds=0.01, max_count=5)
        matrix, warning = self.full_matrix()
        self.assertEqual(matrix, [f"{i}/5" for i in range(1, 6)])
        for phrase in ("::warning::", "unit_shards.max_count", "300", "5", "0.60", "90",
                       "python3 -I tools/repo.py unit-shards --all"):
            self.assertIn(phrase, warning)

    def test_bad_weights_or_policy_fall_back_to_fixed_matrix(self):
        for weights in (None, "invalid JSON", "[]", '{}', '{"test":-1}', '{"test":NaN}',
                        '{"test_a":1e308,"test_b":1e308}'):
            with self.subTest(weights=weights):
                if weights is None:
                    (self.root / "tools/suite-weights.json").unlink()
                else:
                    self.write("tools/suite-weights.json", weights)
                shards, warning = self.full_matrix()
                self.assertEqual(shards, [f"{i}/24" for i in range(1, 25)])
                self.assertIn("::warning::", warning)
                self.assertIn("python3 -I tools/repo.py unit-shards --all", warning)
        self.write("tools/suite-weights.json", json.dumps(self.weights))
        self.policy(target_seconds=0)
        shards, warning = self.full_matrix()
        self.assertEqual(shards, [f"{i}/24" for i in range(1, 25)])
        self.assertIn("target_seconds", warning)

    def test_every_test_runs_once_under_the_computed_count(self):
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(UnitShards)
        cases = list(performance.test_cases(suite))
        weights = {case.id(): i for i, case in enumerate(cases[:3])}
        self.write("tools/suite-weights.json", json.dumps(weights))
        self.ids = [case.id() for case in cases]
        self.policy(target_seconds=1, min_count=2, max_count=8, unweighted_test_seconds=0)
        shards, _ = self.full_matrix()
        self.assertEqual(shards, self.all_shards)
        with patch.object(performance, "__file__", self.root / "tools/performance.py"):
            actual = [test.id() for shard in shards
                      for test in performance.test_cases(performance.suite_shard(suite, *performance.shard_spec(shard)))]
        self.assertCountEqual(actual, [case.id() for case in cases])

    def test_invalid_weights_still_let_workers_partition_the_suite(self):
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(UnitShards)
        self.write("tools/suite-weights.json", "not JSON")
        with patch.object(performance, "__file__", self.root / "tools/performance.py"):
            actual = [test.id() for i in range(1, 25)
                      for test in performance.test_cases(performance.suite_shard(suite, i, 24))]
        self.assertCountEqual(actual, [case.id() for case in performance.test_cases(suite)])

    def test_changed_test_uses_its_partition(self):
        self.assertEqual(self.selected("tests/test_beta.py"), ["2/3"])

    def test_changed_module_reaches_test_through_relative_import(self):
        self.assertEqual(self.selected("tools/leaf.py"), ["1/3"])

    def test_unmapped_code_runs_all_shards_even_with_a_changed_test(self):
        self.assertEqual(self.selected("tools/dynamic.py", "tests/test_beta.py"), self.all_shards)

    def test_shared_infrastructure_runs_all_shards(self):
        for path in unit_shards.SHARED | {"tests/_isolation.py", "tests/fixtures/data.json", "tests/fixtures/sample.md"}:
            with self.subTest(path=path):
                self.assertEqual(self.selected(path), self.all_shards)

    def test_docs_only_runs_no_shards(self):
        self.assertEqual(self.selected("README.md", "skills/example/references/design.md"), [])

    def test_policy_and_data_markdown_run_all_shards(self):
        for path in (".agents/orchestration.md", "AGENTS.md",
                     "skills/agent-orchestration/references/changelog-archive-1.md"):
            with self.subTest(path=path):
                self.assertEqual(self.selected(path), self.all_shards)

    def test_shard_policy_changes_run_all_shards(self):
        self.assertEqual(self.selected("tools/versions.json"), self.all_shards)

    def test_dynamically_loaded_script_covers_cli_tests_with_a_static_importer(self):
        script = "skills/example/scripts/orch_mod.py"
        self.write(script, "")
        self.write("skills/example/scripts/orch.py",
                   "from importlib.util import spec_from_file_location\n"
                   "spec_from_file_location('orch_mod', 'orch_mod.py')\n")
        self.write("tests/test_alpha.py", "import orch_mod\n")
        self.write("tests/test_beta.py", "import subprocess\nsubprocess.run(['python3', 'orch.py'])\n")
        self.sources.update({script, "skills/example/scripts/orch.py"})
        self.assertEqual(self.selected(script), self.all_shards)

    def test_dynamic_matrix_and_cpu_budget_in_validate_workflow(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("shard: ${{ fromJSON(needs.unit_selection.outputs.shards) }}", text)
        self.assertNotIn('"1/24"', text)
        self.assertEqual(re.findall(r"--suite-seconds (\d+)", text), [str(unit_shards.CPU_BUDGET)])

    def test_failed_git_diff_runs_all_shards(self):
        out, err = io.StringIO(), io.StringIO()
        with (patch.object(unit_shards, "changed_unit_paths", side_effect=subprocess.CalledProcessError(1, "git")),
              patch.object(unit_shards, "discover_ids", return_value=self.ids),
              contextlib.redirect_stdout(out), contextlib.redirect_stderr(err)):
            self.assertEqual(unit_shards.run_selection(self.root, "origin/main"), 0)
        self.assertEqual(json.loads(out.getvalue()), self.all_shards)
        self.assertIn("shard selection failed", err.getvalue())

    def test_run_uses_the_ci_budget_and_reports_failure(self):
        with (patch.object(unit_shards, "changed_unit_paths"),
              patch.object(unit_shards, "discover_ids", return_value=self.ids),
              patch.object(unit_shards, "select_shards", return_value=["2/24"]),
              patch.object(unit_shards.subprocess, "call", return_value=1) as run,
              contextlib.redirect_stdout(io.StringIO())):
            self.assertEqual(unit_shards.run_selection(self.root, "origin/main", run=True), 1)
        self.assertEqual(run.call_args.args[0][-6:], ["--suite", "--full", "--suite-seconds", "90", "--shard", "2/24"])
