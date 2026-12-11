import json
import os
import tempfile
import unittest

from tests._isolation import isolate_module
from tests._orch_test_support import _run, _sel, _write, orch

setUpModule = isolate_module


class MeasuredCostTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.assets = os.path.join(self.tmp.name, "assets.yaml")
        self.ledger = os.path.join(self.tmp.name, "ledger.jsonl")
        _write(self.assets, "providers:\n  - id: first\n  - id: second\n")
        self.available = "first:gpt-6-2-sol,second:gpt-6-2-sol"

    def select(self):
        return _run(orch.select, _sel(self.assets, self.available, complexity="standard", risk="low", now="2026-11-20T21:00:00Z"))

    def history(self, count=5, complexity="standard", timestamp="2026-11-20T20:00:00Z"):
        rows = []
        for provider in ("first", "second"):
            for i in range(count):
                common = {"ts": timestamp, "repo": "example", "ref": f"{provider}-{i}"}
                rows.append({**common, "event": "select", "provider": provider, "model": "gpt-6-2-sol", "effort": "low", "complexity": complexity})
                for j in range(2 if provider == "first" else 1):
                    rows.append({**common, "event": "review-round", "role": "reviewer", "run_id": f"{i}-{j}"})
                rows.append({**common, "event": "complete", "outcome": "ok"})
        with open(self.ledger, "w", encoding="utf-8") as f:
            f.writelines(json.dumps(row) + "\n" for row in rows)

    def test_no_history_preserves_order(self):
        rc, out = self.select()
        self.assertEqual(rc, 0, out)
        self.assertIn("dispatch first/", out)

    def test_enough_history_prefers_fewer_review_rounds(self):
        self.history()
        rc, out = self.select()
        self.assertEqual(rc, 0, out)
        self.assertIn("dispatch second/", out)
        self.assertIn("measured ranking decided by review rounds/item", out)

    def test_insufficient_or_outside_window_or_wrong_complexity_preserves_order(self):
        for count, complexity, timestamp in ((4, "standard", "2026-11-20T20:00:00Z"), (5, "hard", "2026-11-20T20:00:00Z"),
                                             (5, "standard", "2026-10-01T20:00:00Z")):
            with self.subTest(count=count, complexity=complexity, timestamp=timestamp):
                self.history(count, complexity, timestamp)
                self.assertIn("dispatch first/", self.select()[1])

    def test_disabled_restores_order(self):
        self.history()
        _write(self.assets, "providers:\n  - id: first\n  - id: second\npreferences:\n  select:\n    measured_cost:\n      enabled: false\n")
        self.assertIn("dispatch first/", self.select()[1])

    def test_exhausted_and_avoided_candidates_remain_excluded(self):
        self.history()
        for setting in ("status: exhausted", "policy: avoid"):
            with self.subTest(setting=setting):
                _write(self.assets, f"providers:\n  - id: first\n  - id: second\n    {setting}\n")
                self.assertIn("dispatch first/", self.select()[1])

    def test_min_items_and_window_overrides(self):
        self.history(4, timestamp="2026-10-15T20:00:00Z")
        _write(self.assets, "providers:\n  - id: first\n  - id: second\npreferences:\n  select:\n    measured_cost:\n      min_items: 4\n      window_days: 60\n")
        self.assertIn("dispatch second/", self.select()[1])

    def test_rework_breaks_equal_review_round_tie(self):
        self.history()
        with open(self.ledger, encoding="utf-8") as f:
            rows = [json.loads(line) for line in f]
        rows = [row for row in rows if not (row["event"] == "review-round" and row["run_id"].endswith("-1"))]
        for row in rows:
            if row["event"] == "complete" and row["ref"].startswith("first-"):
                row["outcome"] = "rework"
        with open(self.ledger, "w", encoding="utf-8") as f:
            f.writelines(json.dumps(row) + "\n" for row in rows)
        out = self.select()[1]
        self.assertIn("dispatch second/", out)
        self.assertIn("measured ranking decided by rework rate", out)

    def test_escalation_breaks_equal_review_and_rework_tie(self):
        self.history()
        with open(self.ledger, encoding="utf-8") as f:
            rows = [json.loads(line) for line in f]
        rows = [row for row in rows if not (row["event"] == "review-round" and row["run_id"].endswith("-1"))]
        for index, row in enumerate(rows):
            if row["event"] == "complete" and row["ref"] == "first-0":
                rows.insert(index, {**row, "event": "escalate", "from": "first:gpt-6-2-sol@low"})
                break
        with open(self.ledger, "w", encoding="utf-8") as f:
            f.writelines(json.dumps(row) + "\n" for row in rows)
        out = self.select()[1]
        self.assertIn("dispatch second/", out)
        self.assertIn("measured ranking decided by escalations/item", out)
