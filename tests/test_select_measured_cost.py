import json
import os
import tempfile
import unittest
from unittest import mock

from tests._isolation import isolate_module
from tests._orch_test_support import CATALOG_PATH, _Args, _run, _sel, _write, orch

setUpModule = isolate_module


class MeasuredCostTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.assets = os.path.join(self.tmp.name, "assets.yaml")
        self.ledger = os.path.join(self.tmp.name, "ledger.jsonl")
        _write(self.assets, "providers:\n  - id: first\n    effort_key: reasoning_effort\n  - id: second\n    effort_key: reasoning_effort\n")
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

    def read_rows(self):
        with open(self.ledger, encoding="utf-8") as f:
            return [json.loads(line) for line in f]

    def write_rows(self, rows):
        with open(self.ledger, "w", encoding="utf-8") as f:
            f.writelines(json.dumps(row) + "\n" for row in rows)

    def test_malformed_repo_and_review_run_id_are_skipped(self):
        self.history()
        rows = self.read_rows()
        rows.insert(0, {"event": "select", "repo": [], "ref": "broken"})
        rows.insert(2, {"event": "review-round", "repo": "example", "ref": "first-0", "run_id": {}})
        self.write_rows(rows)
        rc, out = self.select()
        self.assertEqual(rc, 0, out)
        self.assertIn("dispatch second/", out)

    def test_unexpected_error_falls_back_with_one_note(self):
        self.history()
        reports = orch._sibling_module("orch_ledger_reports")
        with mock.patch.object(reports, "measured_costs", side_effect=RuntimeError("injected")):
            rc, out = self.select()
        self.assertEqual(rc, 0, out)
        self.assertIn("dispatch first/", out)
        self.assertEqual(out.count("note: measured cost unavailable"), 1)
        self.assertIn("orch.py ledger-check --ledger", out)

    def test_incomplete_handback_keeps_attempt_until_completion(self):
        self.history()
        rows = self.read_rows()
        expanded = []
        for row in rows:
            if row["event"] == "complete" and row["ref"].startswith("second-"):
                expanded.append({**row, "outcome": "incomplete"})
            expanded.append(row)
        self.write_rows(expanded)
        self.assertIn("dispatch second/", self.select()[1])

    def test_effective_rung_overrides_requested_fields(self):
        self.history()
        rows = self.read_rows()
        for row in rows:
            if row["event"] == "select":
                actual = row["provider"]
                row["provider"] = "first" if actual == "second" else "second"
            elif row["event"] == "complete":
                actual = row["ref"].split("-")[0]
                row["effective"] = f"{actual}:gpt-6-2-sol@low"
        self.write_rows(rows)
        self.assertIn("dispatch second/", self.select()[1])

    def test_repo_alias_joins_selection_and_completion(self):
        self.history()
        rows = self.read_rows()
        for row in rows:
            if row["event"] == "select":
                row["repo"] = "old-repo"
            else:
                row["repo"] = "new-repo"
        self.write_rows(rows)
        _write(self.assets, "providers: [{id: first}, {id: second}]\npreferences:\n  ledger:\n    repo_aliases: {old-repo: new-repo}\n")
        self.assertIn("dispatch second/", self.select()[1])

    def test_measured_change_after_first_candidate_is_explained(self):
        self.history()
        rows = self.read_rows()
        for row in list(rows):
            if row["ref"].startswith("second-"):
                copy = dict(row, ref=row["ref"].replace("second-", "third-"))
                if copy["event"] == "select":
                    copy["provider"] = "third"
                if copy["event"] != "review-round":
                    rows.append(copy)
        # The first rung has zero rounds and stays first; third overtakes second.
        rows = [row for row in rows if not (row["event"] == "review-round" and row["ref"].startswith("first-"))]
        self.write_rows(rows)
        _write(self.assets, "providers: [{id: first}, {id: second}, {id: third}]\n")
        self.available += ",third:gpt-6-2-sol"
        out = self.select()[1]
        self.assertIn("dispatch first/", out)
        self.assertIn("measured ranking decided by review rounds/item: third:", out)

    def launch(self):
        spec = os.path.join(self.tmp.name, "task.launch.yaml")
        output = os.path.join(self.tmp.name, "payload.json")
        _write(os.path.join(self.tmp.name, "brief.md"), "GOAL: Implement the task.\n")
        _write(spec, "role: implementer\nbrief: brief.md\n"
               "rubric: {size: 1, uncertainty: 1, deps: 0, consequences: 0, verification: 0, coordination: 0}\n"
               "available: [first:gpt-6-2-sol, second:gpt-6-2-sol]\n")
        args = _Args(assets=self.assets, catalog=CATALOG_PATH, now="2026-11-20T21:00:00Z",
                     no_probe=True, out=output, available=None, full=True)
        args.spec = spec
        rc, out = _run(orch.launch_cmd, args)
        self.assertEqual(rc, 0, out)
        with open(output, encoding="utf-8") as f:
            return json.load(f)["modelSelection"]["instanceId"]

    def test_launch_matches_select_for_measured_cost_and_handbacks(self):
        self.history()
        self.assertIn("dispatch second/", self.select()[1])
        self.assertEqual(self.launch(), "second")
        rows = []
        for i in range(2):
            rows.append({"ts": "2026-11-20T20:00:00Z", "event": "complete", "repo": "example", "ref": f"h-{i}",
                         "outcome": "incomplete", "effective": "first:gpt-6-2-sol@low", "run_id": f"run-{i}"})
        self.write_rows(rows)
        self.assertIn("dispatch second/", self.select()[1])
        self.assertEqual(self.launch(), "second")
