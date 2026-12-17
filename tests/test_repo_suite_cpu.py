"""The suite CPU advisory is visible in compact and full checks."""

import json
from pathlib import Path
import unittest
from unittest.mock import patch

from tests._isolation import isolate_module
from tests.test_repo import fixture_dir, git, repo, write
from tools.performance import getrusage
from tools.repo_suite_cpu import check_suite_cpu

setUpModule = isolate_module
WEIGHTS = "tools/suite-weights.json"
OLD_TEST = "tests/test_existing.py"
OLD_NAME = "test_existing.Sample.test_existing"
TEST_SOURCE = "import unittest\nclass Sample(unittest.TestCase):\n    def test_existing(self): return 1\n"


class TestSuiteCpu(unittest.TestCase):
    def fixture(self, **settings):
        root = fixture_dir(self)
        write(root, OLD_TEST, TEST_SOURCE)
        write(root, WEIGHTS, json.dumps({OLD_NAME: 17.7}))
        policy = Path(root, "tools/versions.json")
        data = json.loads(policy.read_text())
        data["suite_cpu"] = settings
        policy.write_text(json.dumps(data))
        repo._git_repo(root)
        return root

    def check(self, root, full=False):
        lines = []
        self.assertEqual(repo.cmd_check(root, "HEAD", out=lines.append, full=full), 0, lines)
        self.assertTrue(lines[-1].startswith("ok:"), lines)
        return lines

    def test_edits_report_recorded_cpu_without_warning(self):
        root = self.fixture()
        write(root, OLD_TEST, TEST_SOURCE.replace("return 1", "return 2"))
        for full in (False, True):
            with self.subTest(full=full):
                lines = self.check(root, full)
                self.assertIn("changed: 1 tests, recorded 17.7 s", lines)
                self.assertTrue(any(line.startswith("suite-cpu: +0.0 s (0 new tests;") for line in lines), lines)
                self.assertFalse(any(line.startswith("warning: suite-cpu:") for line in lines), lines)

    @unittest.skipUnless(getrusage, "requires child CPU accounting")
    def test_new_method_measures_child_process_cpu_and_warns(self):
        root = self.fixture(warning_seconds=0.35)
        write(root, OLD_TEST, TEST_SOURCE.replace("return 1", "self.fail('old test must not run')") + """
    def test_new(self):
        import subprocess, sys
        for _ in range(40):
            subprocess.run([sys.executable, "-c",
                            "from time import process_time as t; end=t()+0.01; exec('while t()<end: pass')"],
                           check=True)
""")
        lines = self.check(root)
        self.assertTrue(any(line.startswith("suite-cpu: +") and "1 new tests" in line
                            and "test_existing.Sample.test_new" in line for line in lines), lines)
        self.assertIn("changed: 1 tests, recorded 17.7 s", lines)
        warnings = [line for line in lines if line.startswith("warning: suite-cpu:")]
        self.assertEqual(len(warnings), 1, lines)
        self.assertIn("share a fixture or subprocess across cases, run in-process, or merge cases", warnings[0])

    @unittest.skipUnless(getrusage, "requires child CPU accounting")
    def test_new_methods_share_class_and_module_fixtures(self):
        root = self.fixture(warning_seconds=0.15)
        write(root, "tests/test_fixture_cost.py", """\
import unittest
from time import process_time

events = []
def spend_cpu():
    end = process_time() + 0.06
    while process_time() < end:
        pass

def setUpModule():
    events.append("module")
    spend_cpu()

class Shared(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        events.append("class")
        spend_cpu()

    def setUp(self):
        spend_cpu()

    def test_one(self):
        self.assertEqual(events, ["module", "class"])
        events.append("one")

    def test_two(self):
        self.assertEqual(events, ["module", "class", "one"])
""")
        lines = self.check(root)
        self.assertTrue(any(line.startswith("suite-cpu: +") and "2 new tests" in line
                            and "shared fixtures" in line and "unmeasured" not in line for line in lines), lines)
        self.assertTrue(any(line.startswith("warning: suite-cpu:") and "exceeds" in line for line in lines), lines)

    def test_rename_keeps_the_recorded_weight_out_of_growth(self):
        root = self.fixture()
        git(root, "mv", OLD_TEST, "tests/test_renamed.py")
        write(root, "tests/test_renamed.py", TEST_SOURCE.replace("class Sample", "class Moved")
              .replace("test_existing", "test_renamed"))
        lines = self.check(root)
        self.assertIn("moved: 1 tests, recorded 17.7 s", lines)
        self.assertTrue(any(line.startswith("suite-cpu: +0.0 s (0 new tests;") for line in lines), lines)
        self.assertFalse(any(line.startswith("warning: suite-cpu:") for line in lines), lines)

    def test_invalid_policy_is_advisory(self):
        for settings, key in (({"warning_seconds": True}, "warning_seconds"),
                              ({"measure_timeout_seconds": 0}, "measure_timeout_seconds")):
            with self.subTest(key=key):
                lines = self.check(self.fixture(**settings))
                self.assertTrue(any(line.startswith("warning: suite-cpu:") and f"suite_cpu.{key}" in line
                                    and "action:" in line for line in lines), lines)

    def test_unreadable_file_does_not_hide_other_tests(self):
        root = self.fixture()
        write(root, OLD_TEST, TEST_SOURCE.replace("return 1", "return 2"))
        write(root, "tests/test_known.py", TEST_SOURCE)
        name = "test_known.Sample.test_existing"
        write(root, WEIGHTS, json.dumps({OLD_NAME: 17.7, name: 4.0}))
        read_bytes = Path.read_bytes

        def read(path):
            if path == Path(root, OLD_TEST):
                raise PermissionError("fixture permission failure")
            return read_bytes(path)

        with patch.object(Path, "read_bytes", read):
            lines = self.check(root)
        self.assertTrue(any(line.startswith("warning: suite-cpu:") and OLD_TEST in line
                            and "action:" in line for line in lines), lines)
        self.assertIn(f"suite-cpu: +4.0 s (1 new tests; heaviest: {name} 4.0 s)", lines)

    def test_git_failure_is_advisory(self):
        root = self.fixture()
        report = repo.Report()
        check_suite_cpu(root, report, "broken-ref", lambda argv, cwd: (1, "fixture Git failure"))
        self.assertEqual(report.errors, [])
        warning, = report.render()
        self.assertIn("warning: suite-cpu:", warning)
        self.assertIn("git merge-base", warning)
        self.assertIn("python3 tools/repo.py check --base broken-ref", warning)

    @unittest.skipUnless(getrusage, "requires child CPU accounting")
    def test_timeout_or_failure_prints_the_measurement_command(self):
        for timeout, body, reason in ((0.25, "import time; time.sleep(10)", "timed out"),
                                      (60, "self.fail('test failure')", "exited 1")):
            with self.subTest(reason=reason):
                root = self.fixture(measure_timeout_seconds=timeout)
                write(root, "tests/test_unmeasured.py", TEST_SOURCE.replace("return 1", body))
                lines = self.check(root)
                warnings = [line for line in lines if line.startswith("warning: suite-cpu:")]
                warning, = warnings
                self.assertIn("1 new tests unmeasured", warning)
                self.assertIn(reason, warning)
                self.assertIn("--measure-tests test_unmeasured.Sample.test_existing", warning)
