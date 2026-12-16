"""Guard coverage for split ledger modules."""

from pathlib import Path
import unittest
from unittest.mock import patch

from tools import repo_hot_path
from tools.repo_common import Report


ROOT = Path(__file__).resolve().parents[1]


class LedgerHotPathCoverage(unittest.TestCase):
    def test_ledger_splits_are_reachable_and_audit_readers_are_guarded(self):
        reachable = repo_hot_path._reachable(repo_hot_path._trees(ROOT))
        self.assertIn("orch_ledger_audit", reachable)
        self.assertIn("orch_ledger_fields", reachable)
        for function in ("_ledger_gaps", "_ledger_daily"):
            key = ("orch_ledger_audit", function, "iter_entries")
            with self.subTest(function=function), patch.dict(repo_hot_path.EXCEPTIONS):
                repo_hot_path.EXCEPTIONS.pop(key)
                report = Report()
                repo_hot_path.check_hot_path(ROOT, report)
                self.assertTrue(any("orch_ledger_audit.py:" in error and f"{function} calls iter_entries" in error
                                    for error in report.errors), report.errors)
