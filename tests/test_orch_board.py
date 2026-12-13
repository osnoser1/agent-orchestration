import json
import os
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from tests._isolation import isolate_module, run_cli  # noqa: E402
from tests._orch_test_support import ORCH, _Args, _write, orch, _run_orch  # noqa: E402

setUpModule = isolate_module


class TestBoard(unittest.TestCase):
    """orch.py board: one row per Items-table row across every plan's "Current state" (references/supervision.md)."""

    PLAN = ("# Q\n## Current state (rewrite in place)\n- quota ok\n### Items\n"
            "| Item | What | State | PR / issue | Needs owner |\n|---|---|---|---|---|\n"
            "| A | cart badge count fix | landed | #748 | no |\n"
            "| B | checkout copy fixes | ready, held | #751 | yes: approve the merge |\n"
            "| C | price rounding | review | #752 | maybe |\n## Remaining batches\n- b3\n")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.plans = os.path.join(self.tmp.name, "plans")
        os.makedirs(self.plans)
        _write(os.path.join(self.plans, "shop.md"), self.PLAN)
        _write(os.path.join(self.plans, "project-c.md"), "# C\n## Current state\n- open: deploy\n")
        _write(os.path.join(self.plans, "shop-brief.md"), "GOAL: fix it\n")  # a brief, not a plan
        _write(os.path.join(self.plans, "shop.log.md"), "## Current state\n| Item | Needs owner |\n|---|---|\n| old | yes: x |\n")

    def cli(self, *args):
        p = run_cli(ORCH, "board", *args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    universal_newlines=True, cwd=self.tmp.name)
        return p.returncode, p.stdout

    def test_rows_put_owner_decisions_first_and_flag_plans_without_a_table(self):
        rc, out = self.cli("--plans-dir", self.plans)
        self.assertEqual(rc, 0, out)
        lines = out.strip().splitlines()
        self.assertEqual(lines[0], "board: 2 plan(s), 3 item(s), 1 need the owner")
        self.assertEqual(lines[1], "shop: B checkout copy fixes | ready, held | #751 | needs owner: yes, approve the merge | B: needs-owner, blocked"
                         f" | plan {os.path.join(self.plans, 'shop.md')} | item B")
        self.assertIn("shop: A cart badge count fix | landed | #748 | needs owner: no | A: done, finished", lines)
        self.assertIn("shop: C price rounding | review | #752 | needs owner: ? (maybe) | C: in-progress, blocked (invalid Needs owner cell)", lines)
        self.assertIn("project-c: no Items table in Current state", lines)
        self.assertNotIn("old", out)
        self.assertEqual(lines[-1], "action: bring the 1 owner decision(s) to the owner, one line each (SKILL.md Step 7); add an Items table "
                                    'to 1 plan(s) and fix 1 Needs owner cell(s) (references/supervision.md#items-table)')

    def test_json_lists_every_row_with_the_decision(self):
        rc, out = self.cli("--plans-dir", self.plans, "--json")
        page = json.loads(out)
        doc = page["data"]
        self.assertEqual(doc["needs_owner"], 1)
        self.assertTrue(page["decision"]["next"].startswith("bring the 1 owner decision(s)"))
        shop = next(p for p in doc["plans"] if p["plan"] == "shop")
        self.assertEqual([(i["item"], i["needs_owner"], i["decision"]) for i in shop["items"]],
                         [("A cart badge count fix", False, None), ("B checkout copy fixes", True, "approve the merge"),
                          ("C price rounding", None, None)])
        self.assertFalse(next(p for p in doc["plans"] if p["plan"] == "project-c")["has_items"])

    def test_default_folder_sits_next_to_assets_and_a_clean_board_is_ok(self):
        os.remove(os.path.join(self.plans, "project-c.md"))
        _write(os.path.join(self.plans, "shop.md"), self.PLAN.replace("| maybe |", "| no |").replace("yes: approve the merge", "no"))
        rc, out = self.cli("--assets", os.path.join(self.tmp.name, "assets.yaml"))
        self.assertEqual(out.strip().splitlines()[-1], "ok: 3 item(s) across 1 plan(s); none needs the owner")
        rc, out = self.cli("--plans-dir", os.path.join(self.tmp.name, "nope"))
        self.assertTrue(out.strip().startswith("board: 0 plan(s)"), out)
        self.assertIn("ok: no plans folder at", out.strip().splitlines()[-1])

    def test_a_row_wider_than_the_header_needs_attention(self):
        # Review of #47: an extra cell moved a real decision out of the Needs owner column.
        _write(os.path.join(self.plans, "project-c.md"), "## Current state\n| Item | State | PR / issue | Needs owner |\n|---|---|---|---|\n"
               "| fix A | waiting | #47 | no | yes: approve release |\n")
        rc, out = self.cli("--plans-dir", self.plans)
        self.assertIn("project-c: fix A | waiting | #47 | needs owner: ? (row has 5 cells, header 4)", out)
        rc, out = _run_orch(orch.plan_check_cmd, _Args(plan=os.path.join(self.plans, "project-c.md"), max_lines=150, max_kb=40, full=False))
        self.assertIn("warn: 1 Items row(s) whose cell count differs from the header: fix A", out)
        self.assertFalse(out.strip().splitlines()[-1].startswith("action: ok"), out)

    def test_fenced_examples_are_not_plan_data(self):
        # Review of #47: a fenced example table was published as a real decision.
        _write(os.path.join(self.plans, "project-c.md"), "# C\n```markdown\n## Current state\n| Item | Needs owner |\n|---|---|\n"
               "| sample | yes: SAMPLE_SENTINEL |\n```\n## Current state\n~~~\n| Item | Needs owner |\n|---|---|\n| s2 | yes: SENTINEL_2 |\n~~~\n- real\n")
        rc, out = self.cli("--plans-dir", self.plans, "--json")
        self.assertNotIn("SENTINEL", out)
        self.assertFalse(next(p for p in json.loads(out)["data"]["plans"] if p["plan"] == "project-c")["has_items"])

    def test_unreadable_plan_makes_the_board_partial(self):
        # Review of #47: an unreadable plan counted as a brief and the board ended ok.
        _write(os.path.join(self.plans, "shop.md"), self.PLAN.replace("| maybe |", "| no |").replace("yes: approve the merge", "no"))
        os.remove(os.path.join(self.plans, "project-c.md"))
        os.makedirs(os.path.join(self.plans, "locked.md"))  # a directory named like a plan cannot be read, even as root
        rc, out = self.cli("--plans-dir", self.plans)
        self.assertIn("locked: unreadable plan file", out)
        self.assertIn("1 unreadable", out.splitlines()[0])
        self.assertEqual(out.strip().splitlines()[-1], "action: restore read access to 1 plan file(s) (the board is partial), then rerun board")
        doc = json.loads(self.cli("--plans-dir", self.plans, "--json")[1])["data"]
        self.assertEqual(doc["unreadable"], ["locked"])

    def test_json_and_messages_carry_no_absolute_path(self):
        # Review of #47: plans_dir and the missing-folder message exposed the absolute local path.
        rc, out = self.cli("--plans-dir", self.plans, "--json")
        shown = json.loads(out)["data"]["plans_dir"]  # "plans", or "~/…/plans" when the temp folder sits under HOME
        self.assertEqual(shown, orch._safe_path(self.plans))
        self.assertTrue(shown == "plans" or shown.startswith("~/"), shown)
        rc, out = self.cli("--plans-dir", os.path.join(self.tmp.name, "nope"))
        self.assertNotIn(os.path.realpath(self.tmp.name), out)
        self.assertIn(f"ok: no plans folder at {orch._safe_path(os.path.join(self.tmp.name, 'nope'))};", out)
        home = os.path.expanduser("~")
        self.assertEqual(orch._safe_path(os.path.join(home, ".config", "x")), "~/.config/x")
        rc, out = _run_orch(orch.plan_check_cmd, _Args(plan=os.path.join(self.tmp.name, "gone.md"), max_lines=150, max_kb=40, full=False))
        self.assertNotIn(os.path.realpath(self.tmp.name), out)
        self.assertIn(f"error: plan file {orch._safe_path(os.path.join(self.tmp.name, 'gone.md'))} is not readable", out)

    def test_plan_check_reads_the_items_table(self):
        rc, out = _run_orch(orch.plan_check_cmd, _Args(plan=os.path.join(self.plans, "shop.md"), max_lines=150, max_kb=40, full=False))
        self.assertIn("items: 3 row(s), 1 need the owner", out)
        self.assertIn('warn: 1 Items row(s) without "no" or "yes: <decision>" in Needs owner: C price rounding', out)
        self.assertTrue(out.strip().splitlines()[-1].startswith('action: write each Needs owner cell as "no" or "yes: <decision>"'), out)
        self.assertIn("current state: 8 lines", out)  # "## Current state (rewrite in place)" counts as the section



if __name__ == "__main__":
    unittest.main()
