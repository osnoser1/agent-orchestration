import os
import unittest
from pathlib import Path

from tests._isolation import isolate_module
from tests._orch_test_support import _hours_ago, _OrchCliFixture

setUpModule = isolate_module


def friction(**kw):
    return {"event": "friction", "ts": _hours_ago(3), "repo": "demo-app", "ref": "i", "severity": "P3", "category": "navigation", **kw}


def start(claim="c1", hours=1):
    return {"event": "retro", "phase": "start", "claim": claim, "repo": "demo-app", "ts": _hours_ago(hours)}


def filing(ref="g1", hours=1, **kw):
    return {"event": "filing", "ref": ref, "repo": "demo-app", "ts": _hours_ago(hours), "rows": [1], "claim": "c1", **kw}


class TestRetroCheckCli(_OrchCliFixture):
    def check(self, *args, repo="demo-app", **kw):
        return self.cli("retro-check", "--repo", repo, *args, **kw)

    def file_(self, *args, **kw):
        return self.check("--file", "g1", "--claim", "c1", *args, **kw)

    def test_another_claims_finish_leaves_the_retro_running(self):
        self.seed(friction(), start(), {"event": "retro", "claim": "zz", "repo": "demo-app", "ts": _hours_ago(1)})
        self.assertIn("retro already running", self.check())

    def test_expired_reservation_frees_its_rows(self):
        self.seed(friction(), filing(hours=30))
        self.assertIn("friction: 1 new row(s)", self.check())

    def test_linked_reservation_cannot_be_released(self):
        self.seed(friction(), start(), filing(issue="o/r#1"))
        out = self.file_("--release", want=1)
        self.assertEqual(out.splitlines()[-1], "action: release a reservation only after confirming it has no filed issue")

    def test_release_is_written_once(self):
        self.seed(friction(), start(), filing())
        self.file_("--release")
        before = len(self.rows())
        self.file_("--release")
        self.assertEqual(len(self.rows()), before)

    def test_reservation_of_another_claim_needs_a_new_group(self):
        self.seed(friction(), filing(claim="c0"), start())
        self.assertIn("use a new --file group ID", self.file_(want=1))

    def test_reservation_rows_cannot_change(self):
        self.seed(friction(), friction(), start(), filing())
        self.assertIn("use a new --file group ID", self.file_("--rows", "2", want=1))

    def test_linked_group_cannot_move_to_another_issue(self):
        self.seed(friction(), start(), filing(issue="o/r#1"))
        self.assertIn("link its actual issue", self.file_("--issue", "o/r#2", want=1))

    def test_rows_after_the_claim_cannot_be_filed(self):
        self.seed(friction(), start(), friction())
        self.assertIn("from this claim's cutoff", self.file_("--rows", "3", want=1))

    def test_claim_view_hides_later_rows(self):
        self.seed(friction(), start(), friction())
        self.assertIn("friction: 1 new row(s)", self.check("--claim", "c1"))

    def test_unknown_claim_is_refused(self):
        self.seed(friction(), start())
        out = self.check("--claim", "zz", want=1)
        self.assertEqual(out.splitlines()[-1], "action: pass the active retro's --claim or start a fresh retro")

    def test_filing_needs_the_live_claim(self):
        self.seed(friction(), start())
        self.check("--file", "g1", "--claim", "zz", "--rows", "1", want=1)
        self.assertEqual(len(self.rows()), 2)

    def test_disabled_bypass_names_only_the_row_threshold(self):
        self.write_assets("  retro: {bypass_severity: off}\n")
        self.assertIn("(0 new friction row(s); a retro starts at 3 rows)", self.check())

    def test_long_repo_name_is_not_repeated_in_the_command(self):
        self.write_assets("  retro: {max_groups_per_day: 1}\n")
        self.check("--dispatch", "a", repo="r" * 90)
        self.assertIn("--repo <the same --repo>", self.check("--dispatch", "b", repo="r" * 90))

    def test_row_ids_are_sorted_and_unique(self):
        self.seed(friction(), friction(), start())
        self.file_("--rows", "2,1,2")
        self.assertEqual(self.rows()[-1]["rows"], [1, 2])

    def test_gate_friction_is_named_in_the_claim_action(self):
        self.write_assets("  retro: {gate_min_resolved: 1, gate_manual_clear_ratio: 0}\n")
        self.seed(start(), {"event": "gate", "gate": "defer", "ref": "demo-app/a", "reason": "hold", "ts": _hours_ago(3)},
                  {"event": "gate", "gate": "defer", "ref": "demo-app/a", "reason": "resolved-override", "ts": _hours_ago(2)})
        out = self.check("--claim", "c1")
        self.assertIn("review gate clears", out.splitlines()[-1])

    def test_future_dispatches_do_not_use_the_cap(self):
        self.write_assets("  retro: {max_groups_per_day: 1}\n")
        self.seed({"event": "dispatch", "ref": "later", "repo": "demo-app", "ts": _hours_ago(-4)})
        self.assertIn("action: dispatch now", self.check("--dispatch", "now"))

    def test_filing_flags_need_a_group(self):
        self.assertIn("use --file GROUP", self.check("--rows", "1", want=1))

    @unittest.skipUnless(hasattr(os, "symlink") and os.name == "posix", "symlinks")
    def test_lock_follows_a_symlinked_ledger(self):
        target = self.root / "real" / "ledger.jsonl"
        target.parent.mkdir()
        target.write_text("", encoding="utf-8")
        self.ledger.symlink_to(target)
        self.check("--dispatch", "a")
        self.assertTrue(Path(str(target) + ".retro.lock").exists())
