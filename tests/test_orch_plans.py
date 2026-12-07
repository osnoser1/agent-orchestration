import os
import shlex
import sys
import tempfile
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from tests._isolation import isolate_module, run_cli  # noqa: E402
from tests._orch_test_support import ORCH, _Args, _write, orch, _run_orch  # noqa: E402

setUpModule = isolate_module


class TestPlanCheck(unittest.TestCase):
    """orch.py plan-check: a plan's "Current state" section stays bounded and history lives in <slug>.log.md."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _plan(self, text, name="queue.md"):
        path = os.path.join(self.tmp.name, name)
        _write(path, text)
        return path

    def _check(self, path, **kw):
        args = dict(plan=path, max_lines=150, max_kb=40, full=False)
        args.update(kw)
        return _run_orch(orch.plan_check_cmd, _Args(**args))

    def test_bounded_plan_passes(self):
        path = self._plan("# Queue\n\n## Current state\n- PR 12 open\n\n## Remaining batches\n- b2\n")
        rc, out = self._check(path)
        self.assertEqual(rc, 0, out)
        self.assertIn("current state: 3 lines", out)
        self.assertTrue(out.strip().splitlines()[-1].startswith("action: ok"), out)

    def test_append_only_log_without_current_state_is_flagged(self):
        path = self._plan("# Queue\n" + "".join("- 2026-11-%02d: appended note\n" % (i % 28 + 1) for i in range(400)))
        rc, out = self._check(path)
        self.assertEqual(rc, 0, out)
        self.assertIn('warn: no "Current state" section', out)
        last = out.strip().splitlines()[-1]
        self.assertTrue(last.startswith('action: add a "## Current state" section (at most 150 lines)'), out)
        self.assertIn("move history to queue.log.md", last)
        self.assertNotIn("KB", last)

    def test_file_bound_alone_points_at_the_largest_section(self):
        # Review of #45: a 3-line state plus 44 KB of pending briefs and no history must not be told to trim state.
        path = self._plan("# Queue\n## Current state\n- a\n- b\n## Remaining batches\n" + "brief text " * 4100 + "\n")
        rc, out = self._check(path)
        self.assertEqual(rc, 0, out)
        self.assertNotIn("warn: current state", out)
        self.assertRegex(out, r"warn: file 4\d KB > 40 KB \(largest section: Remaining batches, 4\d KB\)")
        last = out.strip().splitlines()[-1]
        self.assertTrue(last.startswith("action: bring the file under 40 KB: move long briefs or history out of Remaining batches "
                                        "into files linked from the plan (history: queue.log.md)"), out)
        self.assertNotIn('rewrite "Current state"', last)

    def test_oversized_section_and_file_are_flagged(self):
        body = "## Current state\n" + "x" * 80 + "\n" + "".join("- item %d\n" % i for i in range(160)) + "## History\n" + "y" * 50000 + "\n"
        rc, out = self._check(self._plan(body))
        self.assertEqual(rc, 0, out)
        self.assertIn("warn: current state 162 lines > 150", out)
        self.assertIn("warn: file 51 KB > 40 KB (largest section: History, 49 KB)", out)
        last = out.strip().splitlines()[-1]
        self.assertTrue(last.startswith('action: rewrite "Current state" in place (at most 150 lines); bring the file under 40 KB'), out)
        self.assertIn("move long briefs or history out of History into files linked from the plan", last)

    def test_state_as_the_bulk_is_not_blamed_on_a_small_section(self):
        path = self._plan("# Title\n## Current state\n" + "- %s\n" % ("s" * 60) * 200)
        rc, out = self._check(path, max_kb=5)
        self.assertRegex(out, r"warn: file 1\d KB > 5 KB \(largest section: Current state, 1\d KB\)")
        last = out.strip().splitlines()[-1]
        self.assertIn('bring the file under 5 KB: summarize "Current state" fields and link bulky values from files', last)
        self.assertNotIn("briefs", last)

    def test_three_line_state_holding_the_bulk_is_told_to_summarize(self):
        # Delta review of #45: a 3-line, 44 KB plan whose bulk is Current state has no briefs or history to move.
        path = self._plan("# Q\n## Current state\n- " + "x" * 45000 + "\n")
        rc, out = self._check(path)
        self.assertEqual(rc, 0, out)
        self.assertNotIn("warn: current state", out)
        last = out.strip().splitlines()[-1]
        self.assertTrue(last.startswith('action: bring the file under 40 KB: summarize "Current state"'), out)
        self.assertNotIn("briefs", last)

    def test_long_heading_is_truncated_in_the_decision_line(self):
        name = "B" * 180
        path = self._plan("## Current state\n- a\n## " + name + "\n" + "brief " * 8000 + "\n")
        rc, out = self._check(path)
        for line in out.strip().splitlines():
            self.assertLessEqual(len(line), 350, line)
        self.assertNotIn(name, out)
        self.assertIn("B" * 39 + "…", out.strip().splitlines()[-1])

    def test_section_ends_at_next_heading_of_same_or_higher_level(self):
        path = self._plan("## Current state\n### Open children\n- a\n## Log\n" + "- old\n" * 300 + "## Later\n# Top\n- x\n")
        rc, out = self._check(path, max_lines=5)
        self.assertIn("current state: 3 lines", out)
        self.assertNotIn("warn: current state", out)

    def test_missing_plan_is_an_error(self):
        rc, out = self._check(os.path.join(self.tmp.name, "nope.md"))
        self.assertEqual(rc, 1, out)
        self.assertTrue(out.strip().splitlines()[-1].startswith("action: rebuild the plan file"), out)


class TestItemArguments(unittest.TestCase):
    def test_item_example_preserves_flag_values(self):
        result = run_cli(ORCH, "item", "--event-file", "add", "demo", "add", "Title", "--note", "Title",
                         text=True, capture_output=True)
        example = shlex.split(result.stderr.split("corrected example: ")[1].splitlines()[0])
        self.assertEqual(example[2:], ["item", "--event-file", "add", "demo", "Title", "--note", "Title", "--new"])
        self.assertEqual(orch.build_parser().parse_args(example[2:]).item, "Title")


if __name__ == "__main__":
    unittest.main()
