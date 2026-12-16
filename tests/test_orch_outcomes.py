"""Compare ledger attempts with exact historical joins."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from tests._isolation import isolate_module
from tests._orch_test_support import CATALOG_PATH, _run, orch
from tests.test_land_receipts import ReceiptFixture

setUpModule = isolate_module
NOW = "2026-11-20T21:00:00Z"
EARLY = "2026-11-20T20:00:00Z"
MID = "2026-11-20T20:15:00Z"
LATE = "2026-11-20T20:45:00Z"


class CompareAttempts(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.ledger = root / "ledger.jsonl"
        self.assets = root / "assets.yaml"
        self.assets.write_text("preferences: {ledger: {repo_aliases: {old: demo}}}\n")
        self.module = orch._sibling_module("orch_outcomes")

    def write(self, *rows):
        self.ledger.write_text("".join(json.dumps({"repo": "demo", **row}) + "\n" for row in rows))

    def evidence(self):
        catalog = orch.load_catalog_with_local(CATALOG_PATH, self.assets)
        canonical = self.module._outcome_resolver(orch, catalog)
        hours = self.module._continuation_hours(orch, orch.load_file(self.assets))
        return self.module._evidence(orch, self.ledger, {"old": "demo"}, canonical, orch.get_now(NOW), continuation_hours=hours)

    def compare(self, selectors="engine-a@high,engine-b@low", *flags, rc=0):
        args = orch.build_parser().parse_args([
            "history", "--compare", selectors, "--now", NOW, "--assets", str(self.assets),
            "--ledger", str(self.ledger), *flags,
        ])
        code, output = _run(orch.history_cmd, args)
        self.assertEqual(code, rc, output)
        return output

    def test_review_only_reads_exact_context_without_writing_rows(self):
        self.write(
            {"event": "select", "ts": EARLY, "repo": "old", "ref": "Example ref", "model": "engine-a",
             "effort": "high", "complexity": "hard", "risk": "medium"},
            {"event": "select", "ts": EARLY, "repo": "other", "ref": "Example-ref", "model": "engine-a",
             "effort": "low", "complexity": "trivial", "risk": "low"},
            {"event": "select", "ts": EARLY, "ref": "Example-ref", "model": "engine-b",
             "effort": "low", "complexity": "hard", "risk": "medium"},
            {"event": "review-round", "ts": MID, "ref": "Example-ref", "implementer": "engine-a",
             "run_id": "review-1", "result": "clean"},
            {"event": "review-round", "ts": LATE, "ref": "Example-ref", "implementer": "engine-b",
             "run_id": "review-2", "result": "findings", "finding_classes": {"data-loss": 2, "follow-up": 3}},
        )
        before = self.ledger.read_bytes()
        output = self.compare("engine-a@high,engine-b@low", "--since", MID, "--complexity", "hard", "--risk", "medium")
        self.assertIn("standardized: 1 shared known", output)
        self.assertIn("engine-a@high: recorded 0; derived 1; first clean 1.00; blocking/item 0.00", output)
        self.assertIn("engine-b@low: recorded 0; derived 1; first clean 0.00; blocking/item 2.00", output)
        self.assertIn("median wall min 15.00", output)
        self.assertIn("effort, complexity, risk 1/1", output)
        self.assertEqual(self.ledger.read_bytes(), before)

    def test_receipt_binding_prefers_verified_dispatch_and_joins_hashed_usage(self):
        usage = orch._usage_module()
        base = {"ref": "item-a"}
        selection = {**base, "ts": EARLY, "run_id": "receipt-1", "complexity": "hard", "risk": "low",
                     "rung": "pool-a:engine-a@high"}
        self.write(
            {"event": "select", **base, "ts": EARLY, "run_id": "worker-1",
             "provider": "pool-a", "model": "engine-a", "effort": "high"},
            {"event": "select-receipt", **selection},
            {"event": "select", **selection, "ts": MID, "worker_run": "worker-1",
             "effective": "pool-b:engine-b@low"},
            {"event": "select", **base, "ts": MID, "worker_run": "worker-1",
             "provider": "pool-a", "model": "engine-a", "effort": "high"},
            {"event": "dispatch-check", **base, "ts": MID, "result": "ok", "run_id": "worker-1",
             "effective": "pool-b:engine-b@low"},
            {"event": "usage", "observed_at": LATE, "run_key": usage._run_key("manual", "worker-1"),
             "usage": {"input_tokens": {"value": 120}, "output_tokens": {"value": 30}}},
            {"event": "usage", "observed_at": LATE, "run_key": usage._run_key("manual", "other-worker"),
             "ref": "item-a", "usage": {"input_tokens": {"value": 999}, "output_tokens": {"value": 1}}},
            {"event": "complete", **base, "ts": LATE, "run_id": "worker-1", "outcome": "failed",
             "failure_class": "context-cap"},
            {"event": "review-round", **base, "ts": NOW, "run_id": "review-1", "result": "clean",
             "implementer": "engine-b", "implementer_run": "worker-1"},
        )
        attempt, = self.evidence().attempts
        self.assertEqual(attempt.context(), {"implementer_effort": "low", "implementer_run": "worker-1",
                                             "complexity": "hard", "risk": "low"})
        output = self.compare()
        self.assertIn("risk=low engine-b@low: recorded 1; derived 0", output)
        self.assertIn("median wall min >=30.00; p75 wall min >=30.00; median tokens 150.00", output)
        self.assertIn("tokens, effort, complexity, risk 1/1", output)
        self.assertNotIn("risk=low engine-a@", output)

    def test_catalog_aliases_join_all_evidence_and_reject_overlapping_selectors(self):
        catalog_path = self.assets.with_name("catalog.local.yaml")
        catalog_path.write_text("models:\n  - id: gpt-6-3-astra\n    aliases: [worker-astra, capture-astra]\n")
        ref = {"ref": "item-a"}
        self.write(
            {"event": "select", **ref, "ts": EARLY, "provider": "pool-a", "model": "gpt-6.3-astra",
             "effort": "HIGH", "complexity": "hard", "risk": "low"},
            {"event": "dispatch-check", **ref, "ts": MID, "effective": "pool-a:worker-astra@high",
             "result": "ok", "run_id": "worker-1"},
            {"event": "escalate", **ref, "ts": MID, "from": "pool-a:gpt-6-3-astra@high", "cause": "rework"},
            {"event": "complete", **ref, "ts": LATE, "model": "worker-astra", "run_id": "worker-1", "outcome": "ok"},
            {"event": "review-round", **ref, "ts": NOW, "implementer": "gpt-6-3-astra", "result": "clean"},
            self.usage_row("worker-1", LATE, 100, model="capture-astra"),
        )
        output = self.compare("pool-a:worker-astra@HIGH,engine-b")
        self.assertIn("risk=low pool-a:worker-astra@HIGH: recorded 1; derived 0; first clean 1.00", output)
        self.assertIn("rework 1.00; escalations 1.00; median wall min 30.00", output)
        self.assertIn("median tokens 110.00", output)
        self.assertIn("pass two nonoverlapping", self.compare("worker-astra,gpt-6.3-astra@high", rc=1))
        self.assertEqual(len(self.evidence().attempts), 1)

    @staticmethod
    def usage_row(run, stamp, count, *, model=None):
        return {"event": "usage", "observed_at": stamp, "run_key": orch._usage_module()._run_key("manual", run),
                "model": model, "usage": {"input_tokens": {"value": count}, "output_tokens": {"value": 10}}}

    def test_comparison_caches_latest_usage_as_of_requested_time(self):
        ref = {"ref": "item-a"}
        archive = self.ledger.with_name(self.ledger.name + ".archive-0000000000000001")
        archive.write_text(json.dumps(self.usage_row("worker-1", MID, 100, model="engine-a")) + "\n")
        self.write(
            {"event": "select", **ref, "ts": EARLY, "model": "engine-a", "effort": "high", "run_id": "worker-1"},
            {"event": "complete", **ref, "ts": MID, "run_id": "worker-1", "outcome": "ok"},
            self.usage_row("worker-1", LATE, 200, model="engine-a"),
            self.usage_row("worker-1", "2026-11-20T15:45:00-05:00", 250, model="engine-a"),
        )
        self.assertIn("median tokens 110.00", self.compare("engine-a,engine-b", "--now", MID))
        self.assertIn("median tokens 260.00", self.compare("engine-a,engine-b"))
        self.assertIn("median tokens 110.00", self.compare("engine-a,engine-b", "--now", MID))
        compare_cache = self.ledger.with_name(self.ledger.name + ".compare-cache.json")
        self.assertEqual(len(json.loads(compare_cache.read_text())["archives"][str(archive)]["usage"]), 1)
        self.assertEqual(len(json.loads(compare_cache.read_text())["active"]["usage"]), 0)
        self.evidence()
        selection_cache = self.ledger.with_name(self.ledger.name + ".selection-cache.json")
        self.assertNotIn('"usage":', selection_cache.read_text())

    def test_continuation_keeps_the_exact_rung_and_both_worker_turns(self):
        ref = {"ref": "item-a"}
        rung = {"provider": "pool-a", "model": "engine-a", "effort": "high"}
        self.write(
            {"event": "select", **ref, **rung, "ts": EARLY, "run_id": "worker-1", "complexity": "hard", "risk": "low"},
            {"event": "complete", **ref, **rung, "ts": MID, "run_id": "worker-1", "outcome": "incomplete"},
            {"event": "select", **ref, **rung, "ts": MID, "effort": "low", "run_id": "worker-alt"},
            {"event": "complete", **ref, **rung, "ts": LATE, "run_id": "worker-2", "outcome": "ok"},
            {"event": "complete", **ref, "ts": NOW, "run_id": "worker-2", "outcome": "ok"},
            {"event": "review-round", **ref, "ts": NOW, "implementer": "engine-a", "implementer_run": "worker-2", "result": "clean"},
            self.usage_row("worker-1", MID, 100),
            self.usage_row("worker-2", LATE, 200),
        )
        evidence = self.evidence()
        continued, alternate = evidence.attempts
        self.assertIsNone(alternate.complete)
        self.assertEqual(continued.worker_runs, {"worker-1", "worker-2"})
        self.assertEqual(continued.context(), {"implementer_effort": "high", "implementer_run": "worker-2",
                                               "complexity": "hard", "risk": "low"})
        output = self.compare("engine-a@high,engine-a@low")
        self.assertIn("risk=low engine-a@high: recorded 1; derived 0; first clean 1.00", output)
        self.assertIn("median wall min 45.00; p75 wall min 45.00; median tokens 320.00", output)
        self.assertNotIn("risk=low engine-a@low", output)

    def test_same_rung_selection_after_handback_binds_the_continuation(self):
        ref = {"ref": "item-a"}
        rung = {"provider": "pool-a", "model": "engine-a", "effort": "high"}
        self.write(
            {"event": "select", **ref, **rung, "ts": EARLY, "run_id": "worker-1", "complexity": "hard", "risk": "low"},
            {"event": "complete", **ref, "ts": MID, "run_id": "worker-1", "outcome": "incomplete"},
            {"event": "select", **ref, **rung, "ts": MID, "run_id": "worker-2"},
            {"event": "dispatch-check", **ref, "ts": MID, "run_id": "worker-2", "result": "ok",
             "effective": "pool-a:engine-a@high"},
            {"event": "complete", **ref, "ts": LATE, "run_id": "worker-2", "outcome": "ok"},
            self.usage_row("worker-1", MID, 100),
            self.usage_row("worker-2", LATE, 200),
        )
        output = self.compare()
        self.assertIn("risk=low engine-a@high: recorded 1; derived 0", output)
        self.assertIn("median wall min 45.00; p75 wall min 45.00; median tokens 320.00", output)
        attempt, = self.evidence().attempts
        self.assertEqual(attempt.context(), {"implementer_effort": "high", "implementer_run": "worker-2",
                                             "complexity": "hard", "risk": "low"})

    def test_findings_link_fix_turns_before_first_completion(self):
        ref = {"ref": "item-a"}
        rung = {"provider": "pool-a", "model": "engine-a", "effort": "high"}
        selection = {"event": "select", **ref, **rung, "ts": LATE, "run_id": "worker-4"}
        for selected in (False, True):
            with self.subTest(selected=selected):
                self.write(
                    {"event": "select", **ref, **rung, "ts": EARLY, "run_id": "worker-3",
                     "complexity": "hard", "risk": "low"},
                    {"event": "review-round", **ref, "ts": MID, "run_id": "review-1", "implementer_run": "worker-3",
                     "implementer": "engine-a", "head": "head-1", "result": "findings", "finding_classes": {"security": 1}},
                    *((selection,) if selected else ()),
                    {"event": "complete", **ref, **rung, "ts": LATE, "outcome": "ok"},
                    {"event": "review-round", **ref, "ts": NOW, "run_id": "review-2", "implementer_run": "worker-4" if selected else "worker-3",
                     "implementer": "engine-a", "head": "head-2", "result": "clean"},
                )
                output = self.compare()
                self.assertIn("risk=low engine-a@high: recorded 1; derived 0; first clean 0.00", output)
                self.assertIn("blocking/item 1.00; extra rounds 1.00; rework 1.00", output)
                attempt, = self.evidence().attempts
                self.assertEqual(attempt.worker_runs, {"worker-3", "worker-4"} if selected else {"worker-3"})

    def test_same_rung_selection_after_final_ok_starts_a_new_attempt(self):
        ref = {"ref": "item-a"}
        rung = {"provider": "pool-a", "model": "engine-a", "effort": "high"}
        self.write(
            {"event": "select", **ref, **rung, "ts": EARLY, "run_id": "worker-1"},
            {"event": "complete", **ref, "ts": MID, "run_id": "worker-1", "outcome": "ok"},
            {"event": "review-round", **ref, "ts": MID, "run_id": "review-1", "implementer_run": "worker-1",
             "implementer": "engine-a", "result": "findings", "finding_classes": {"security": 1}},
            {"event": "select", **ref, **rung, "ts": LATE, "run_id": "worker-2"},
            {"event": "complete", **ref, "ts": NOW, "run_id": "worker-2", "outcome": "ok"},
        )
        output = self.compare()
        self.assertIn("engine-a@high: recorded 2; derived 0", output)
        self.assertIn("median wall min 15.00; p75 wall min 15.00", output)
        self.assertEqual([attempt.worker_runs for attempt in self.evidence().attempts], [{"worker-1"}, {"worker-2"}])

    def test_clean_review_closes_before_next_same_rung_selection(self):
        rung = {"ref": "item-a", "provider": "pool-a", "model": "engine-a", "effort": "high"}
        self.write(
            {"event": "select", **rung, "ts": "2026-11-20T18:00:00Z", "run_id": "worker-1"},
            {"event": "review-round", "ref": "item-a", "ts": "2026-11-20T19:00:00Z", "implementer": "engine-a",
             "implementer_run": "worker-1", "run_id": "review-1", "head": "head-1", "result": "clean"},
            {"event": "select", **rung, "ts": "2026-11-20T19:30:00Z", "run_id": "worker-2"},
            {"event": "complete", **rung, "ts": "2026-11-20T20:30:00Z", "outcome": "ok"},
        )
        derived, recorded = self.evidence().attempts
        self.assertEqual((derived.close_reason, recorded.close_reason), ("review", "completion"))
        for attempt in (derived, recorded):
            self.assertEqual((attempt.closed - attempt.start).total_seconds(), 3600)
        self.assertIsNone(derived.complete)
        output = self.compare()
        self.assertIn("engine-a@high: recorded 1; derived 1; first clean 1.00", output)
        self.assertIn("median wall min 60.00; p75 wall min 60.00", output)

    def test_findings_then_clean_and_stalls_close_before_a_later_selection(self):
        rung = {"ref": "item-a", "provider": "pool-a", "model": "engine-a", "effort": "high"}
        for event, reason in (
            ({"event": "review-round", "ref": "item-a", "implementer": "engine-a", "implementer_run": "worker-1",
              "run_id": "review-2", "result": "clean", "head": "head-2"}, "review"),
            ({"event": "stalled-tick", "ref": "item-a", "run_id": "worker-1", "classification": "stalled"}, "stall"),
        ):
            with self.subTest(reason=reason):
                self.write(
                    {"event": "select", **rung, "ts": "2026-11-16T20:00:00Z", "run_id": "worker-1", "risk": "low"},
                    {"event": "review-round", "ref": "item-a", "ts": "2026-11-16T20:15:00Z", "implementer": "engine-a",
                     "implementer_run": "worker-1", "run_id": "review-1", "result": "findings", "head": "head-1",
                     "finding_classes": {"security": 1}},
                    {**event, "ts": "2026-11-16T20:30:00Z"},
                    {"event": "select", **rung, "ts": LATE, "run_id": "worker-2", "risk": "medium"},
                    {"event": "complete", **rung, "ts": NOW, "run_id": "worker-2", "outcome": "ok"},
                )
                first, second = self.evidence().attempts
                self.assertEqual(first.close_reason, reason)
                self.assertEqual(first.worker_runs, {"worker-1"})
                self.assertEqual(second.worker_runs, {"worker-2"})
                bound = ">=" if reason == "stall" else ""
                self.assertIn(f"median wall min {bound}30.00; p75 wall min {bound}30.00", self.compare())

    def test_runless_final_completion_after_stall_preserves_censoring_within_gap(self):
        rung = {"ref": "item-a", "provider": "pool-a", "model": "engine-a", "effort": "high"}
        self.assets.write_text("preferences: {history: {continuation_hours: 1}}\n")
        for when, count in (("2026-11-20T20:59:00Z", 1), ("2026-11-20T21:00:01Z", 2)):
            with self.subTest(when=when):
                self.write(
                    {"event": "select", **rung, "ts": "2026-11-20T19:45:00Z", "run_id": "worker-1"},
                    {"event": "stalled-tick", "ref": "item-a", "ts": EARLY, "run_id": "worker-1", "classification": "stalled"},
                    {"event": "complete", **rung, "ts": when, "outcome": "ok"},
                )
                output = self.compare("engine-a@high,engine-b", "--now", "2026-11-20T21:10:00Z")
                if count == 1:
                    self.assertIn("engine-a@high: recorded 1; derived 0", output)
                    self.assertIn("median wall min >=15.00; p75 wall min >=15.00", output)
                else:
                    self.assertIn("engine-a@high: recorded 1; derived 1", output)

    def test_runless_final_completion_never_attaches_to_an_attempt_with_a_final_completion(self):
        rung = {"ref": "item-a", "provider": "pool-a", "model": "engine-a", "effort": "high"}
        review = {"event": "review-round", "ref": "item-a", "ts": MID, "implementer": "engine-a",
                  "implementer_run": "worker-1", "run_id": "review-1", "result": "clean", "head": "head-1"}
        cases = {
            "stall then ok": ({"event": "complete", **rung, "ts": MID, "outcome": "stall"},),
            "review, ok, then ok": (review, {"event": "complete", **rung, "ts": "2026-11-20T20:20:00Z", "outcome": "ok"}),
        }
        for name, rows in cases.items():
            with self.subTest(name):
                self.write(
                    {"event": "select", **rung, "ts": EARLY, "run_id": "worker-1"}, *rows,
                    {"event": "complete", **rung, "ts": LATE, "outcome": "ok"},
                )
                attempts = self.evidence().attempts
                self.assertEqual(len(attempts), 2)
                self.assertEqual(attempts[-1].complete[1]["outcome"], "ok")

    def test_late_bound_handback_enriches_old_attempt_without_displacing_current_attempt(self):
        review = {"event": "review-round", "ref": "item-a", "implementer": "engine-a"}
        self.write(
            {**review, "ts": EARLY, "run_id": "review-1", "implementer_run": "worker-1", "head": "head-1",
             "result": "findings", "finding_classes": {"security": 1}},
            {**review, "ts": MID, "run_id": "review-2", "implementer_run": "worker-1", "head": "head-2", "result": "clean"},
            {**review, "ts": "2026-11-20T20:30:00Z", "run_id": "review-3", "implementer_run": "worker-2", "head": "head-3",
             "result": "findings", "finding_classes": {"security": 1}},
            {"event": "complete", "ref": "item-a", "ts": LATE, "run_id": "worker-1", "effective": "pool-a:engine-a@high",
             "outcome": "incomplete"},
        )
        output = self.compare("engine-a,engine-b")
        self.assertIn("engine-a: recorded 1; derived 1", output)
        evidence = self.evidence()
        previous, current = evidence.attempts
        self.assertEqual(previous.rung(), ("pool-a", "engine-a", "high"))
        self.assertEqual(previous.closed, orch.get_now(MID))
        self.assertEqual(previous.worker_runs, {"worker-1"})
        item = "demo", "item-a"
        self.assertIs(evidence.by_item[item][previous.rung()], previous)
        self.assertIs(evidence.review_target(item, (None, "engine-a", None), None, orch.get_now(NOW)), current)

    def test_escalation_tracks_source_and_dispatch_opens_a_different_rung(self):
        ref = {"ref": "item-a"}
        self.write(
            {"event": "select", **ref, "ts": EARLY, "provider": "pool-a", "model": "engine-a",
             "effort": "high", "run_id": "worker-1"},
            {"event": "complete", **ref, "ts": MID, "run_id": "worker-1", "outcome": "incomplete"},
            {"event": "escalate", **ref, "ts": MID, "from": "pool-a:engine-a@high", "to": "pool-a:engine-a@low",
             "cause": "rework"},
            {"event": "dispatch-check", **ref, "ts": LATE, "result": "ok", "effective": "pool-a:engine-a@low",
             "run_id": "worker-2"},
            {"event": "complete", **ref, "ts": NOW, "run_id": "worker-2", "outcome": "ok"},
        )
        source, target = self.evidence().attempts
        self.assertEqual(source.escalations, [target.rung()])
        self.assertEqual((source.effort, target.effort), ("high", "low"))
        self.assertEqual((target.dispatch, target.start), (orch.get_now(LATE), orch.get_now(LATE)))
        output = self.compare("engine-a@high,engine-a@low")
        self.assertIn("engine-a@high: recorded 1; derived 0", output)
        self.assertIn("engine-a@low: recorded 1; derived 0", output)
        self.assertIn("rework 1.00; escalations 1.00", output)

    def test_interleaved_items_with_the_same_rung_stay_separate(self):
        rung = {"provider": "pool-a", "model": "engine-a", "effort": "high"}
        self.write(
            {"event": "select", **rung, "ref": "item-a", "run_id": "worker-1", "ts": EARLY},
            {"event": "select", **rung, "ref": "item-b", "run_id": "worker-1", "ts": MID},
            {"event": "complete", "ref": "item-a", "run_id": "worker-2", "ts": LATE, "outcome": "ok"},
            {"event": "review-round", "ref": "item-b", "implementer": "engine-a", "ts": NOW, "result": "clean"},
        )
        item_a, item_b = self.evidence().attempts
        self.assertEqual(item_a.worker_runs, {"worker-1", "worker-2"})
        self.assertEqual(item_b.worker_runs, {"worker-1"})
        self.assertEqual((item_a.close_reason, item_b.close_reason), ("completion", "review"))
        self.assertIn("engine-a@high: recorded 1; derived 1", self.compare())

    def test_continuation_gap_uses_last_event_and_is_strictly_greater(self):
        self.assets.write_text("preferences: {history: {continuation_hours: 1}}\n")
        rung = {"ref": "item-a", "provider": "pool-a", "model": "engine-a", "effort": "high"}
        for when, count in (("2026-11-20T19:20:00Z", 1), ("2026-11-20T19:20:01Z", 2)):
            with self.subTest(when=when):
                self.write(
                    {"event": "select", **rung, "run_id": "worker-1", "ts": "2026-11-20T18:00:00Z"},
                    {"event": "complete", **rung, "run_id": "worker-1", "ts": "2026-11-20T18:20:00Z",
                     "outcome": "incomplete"},
                    {"event": "complete", **rung, "run_id": "worker-2", "ts": when, "outcome": "ok"},
                )
                attempts = self.evidence().attempts
                self.assertEqual(len(attempts), count)
                self.assertEqual(attempts[0].close_reason, "completion" if count == 1 else "gap")
                self.assertIn(f"engine-a@high: recorded {count}; derived 0", self.compare())

    def test_check_validates_the_continuation_hours_preference(self):
        for value, code in (("24", 0), ("0", 1), ("true", 1), ("-1", 1)):
            with self.subTest(value=value):
                self.assets.write_text(f"preferences: {{history: {{continuation_hours: {value}}}}}\n")
                args = orch.build_parser().parse_args(["check", "--assets", str(self.assets)])
                exit_code, output = _run(orch.check, args)
                self.assertEqual(exit_code, code, output)
                if code:
                    self.assertIn("preferences.history.continuation_hours", output)
                else:
                    self.assertIn("catalog and assets valid", output)

    def test_missing_selector_qualifiers_are_counted_once_and_only_for_possible_matches(self):
        ref = {"ref": "item-a"}
        self.write(
            {"event": "select", **ref, "ts": EARLY, "provider": "pool-a", "model": "engine-a", "effort": "high",
             "run_id": "worker-1"},
            {"event": "complete", **ref, "ts": MID, "run_id": "worker-1", "outcome": "ok"},
            {"event": "complete", **ref, "ts": LATE, "model": "engine-a", "run_id": "worker-2", "outcome": "ok"},
            {"event": "complete", "ref": "item-b", "ts": LATE, "model": "engine-a", "effort": "low", "outcome": "ok"},
            {"event": "complete", "ref": "item-c", "ts": LATE, "model": "engine-other", "outcome": "ok"},
            {"event": "review-round", "ref": "item-d", "ts": LATE, "implementer": "engine-a", "result": "clean"},
        )
        output = self.compare("pool-a:engine-a@high,pool-b:engine-a@high")
        self.assertIn("advisory: 2 attempt(s) with a completion lack provider or effort required by --compare", output)
        self.assertIn("pool-a:engine-a@high: recorded 1; derived 0", output)
        self.assertIn("advisory: 2 attempt(s)", self.compare("engine-a@high,engine-b"))
        self.assertNotIn("lack provider or effort", self.compare("engine-a,engine-b"))
        self.assertNotIn("lack provider or effort", self.compare("engine-a@high,engine-b", "--since", NOW))

    def test_model_less_completion_recovers_a_bound_review_or_reports_missing_identity(self):
        self.write(
            {"event": "select", "ref": "item-a", "ts": EARLY, "model": "engine-a", "run_id": "worker-1"},
            {"event": "complete", "ref": "item-a", "ts": MID, "run_id": "worker-1", "outcome": "incomplete"},
            {"event": "complete", "ref": "item-a", "ts": LATE, "run_id": "worker-2", "outcome": "ok"},
            {"event": "complete", "ref": "item-b", "ts": LATE, "run_id": "worker-3", "outcome": "ok"},
            {"event": "review-round", "ref": "item-b", "ts": NOW, "implementer": "engine-a",
             "implementer_run": "worker-3", "result": "clean"},
            {"event": "complete", "ref": "item-c", "ts": LATE, "outcome": "ok"},
        )
        output = self.compare("engine-a,engine-b")
        self.assertIn("risk=unknown engine-a: recorded 2; derived 0", output)
        self.assertIn("advisory: 1 completion(s) lack an attributable implementer model", output)
        self.assertIn("worker-2", self.evidence().attempts[0].worker_runs)

    def test_parallel_and_merge_queue_reviews_do_not_create_rework(self):
        ref = {"ref": "item-a"}
        review = {"event": "review-round", **ref, "implementer": "engine-a", "result": "clean"}
        self.write(
            {"event": "select", **ref, "ts": EARLY, "model": "engine-a", "complexity": "hard", "risk": "low"},
            {**review, "ts": MID, "run_id": "review-1", "head": "head-1"},
            {**review, "ts": MID, "run_id": "review-2", "head": "head-1"},
            {**review, "ts": LATE, "run_id": "review-3", "head": "head-2", "scope": "range-diff"},
            {**review, "ts": NOW, "run_id": "review-4", "head": "head-3", "scope": "merge-resolution"},
        )
        output = self.compare("engine-a,engine-b")
        self.assertIn("first clean 1.00; blocking/item 0.00; extra rounds 0.00; rework 0.00", output)
        with self.ledger.open("a") as stream:
            stream.write(json.dumps({**review, "repo": "demo", "ts": NOW, "run_id": "review-5", "head": "head-4"}) + "\n")
        self.assertIn("extra rounds 1.00; rework 0.00", self.compare("engine-a,engine-b"))

    def test_preceding_findings_on_a_distinct_implementation_head_count_as_rework(self):
        review = {"event": "review-round", "ref": "item-a", "implementer": "engine-a"}
        self.write(
            {**review, "ts": EARLY, "run_id": "review-1", "head": "head-1", "result": "clean"},
            {**review, "ts": MID, "run_id": "review-2", "head": "head-1", "result": "findings",
             "finding_classes": {"data-loss": 1}},
            {**review, "ts": LATE, "run_id": "review-3", "head": "head-2", "result": "clean"},
        )
        self.assertIn("first clean 0.00; blocking/item 1.00; extra rounds 1.00; rework 1.00",
                      self.compare("engine-a,engine-b"))

    def test_censored_sample_above_the_quantile_does_not_mark_a_bound(self):
        rows = []
        for minute in (5, 10, 15, 30):
            ref = f"item-{minute}"
            rows.extend((
                {"event": "select", "ts": EARLY, "ref": ref, "model": "engine-a"},
                {"event": "complete", "ts": f"2026-11-20T20:{minute:02}:00Z", "ref": ref,
                 "outcome": "stall" if minute == 30 else "ok"},
            ))
        self.write(*rows)
        self.assertIn("median wall min 12.50; p75 wall min 15.00", self.compare("engine-a,engine-b"))

    def test_late_review_amendment_uses_original_attempt_and_capped_clock(self):
        self.write(
            {"event": "select", "ts": EARLY, "ref": "item-a", "model": "engine-a", "effort": "high",
             "run_id": "worker-1"},
            {"event": "review-round", "ts": MID, "ref": "item-a", "implementer": "engine-a",
             "run_id": "review-1", "result": "findings"},
            {"event": "select", "ts": LATE, "ref": "item-a", "model": "engine-a", "effort": "low",
             "run_id": "worker-2"},
            {"event": "review-round", "ts": MID, "ref": "item-a", "implementer": "engine-a",
             "run_id": "review-1", "result": "findings", "finding_classes": {"regression-vs-base": 1}},
            {"event": "complete", "ts": "2026-11-20T22:00:00Z", "ref": "item-a", "model": "engine-a",
             "run_id": "worker-2", "outcome": "ok"},
        )
        output = self.compare("engine-a@high,engine-a@low")
        self.assertIn("engine-a@high: recorded 0; derived 1; first clean 0.00; blocking/item 1.00; extra rounds 0.00", output)
        self.assertIn("engine-a@low: recorded 0; derived 0", output)
        self.assertIn("standardized: 0 shared known", output)

    def test_standardization_uses_same_stratum_weights_and_keeps_missing_fields_unknown(self):
        rows = []
        for model, risk, count, result in (
            ("engine-a", "low", 3, "clean"), ("engine-a", "high", 1, "findings"),
            ("engine-b", "low", 1, "clean"), ("engine-b", "high", 3, "findings"),
        ):
            for n in range(count):
                ref = f"{model}-{risk}-{n}"
                rows.extend((
                    {"event": "select", "ref": ref, "ts": EARLY, "model": model, "complexity": "hard", "risk": risk},
                    {"event": "review-round", "ref": ref, "ts": LATE, "implementer": model, "result": result},
                ))
        self.write(*rows)
        output = self.compare("engine-a,engine-b")
        for model in ("engine-a", "engine-b"):
            self.assertIn(f"{model}: recorded 0; derived 4; first clean 0.50", output)
        self.assertIn("blocking/item 3/4", output)
        self.assertIn("blocking/item 1/4", output)
        self.assertIn("tokens, effort 0/4", output)
        self.assertIn("pass two nonoverlapping", self.compare("engine-a,engine-a@low", rc=1))

    def test_stall_without_repository_requires_unique_ref(self):
        start = {"event": "select", "ts": EARLY, "ref": "item-a", "model": "engine-a"}
        tick = {"event": "stalled-tick", "ts": MID, "repo": None, "ref": "item-a", "classification": "stalled"}
        self.write(start, tick)
        self.assertIn("median wall min >=15.00", self.compare("engine-a,engine-b"))
        self.write(start, {**start, "repo": "other"}, tick)
        self.assertNotIn(">=15.00", self.compare("engine-a,engine-b"))


class ReviewContextWrite(ReceiptFixture, unittest.TestCase):
    def test_new_round_inherits_context_and_retry_keeps_it(self):
        selected = {"event": "select", "ts": EARLY, "repo": "example", "ref": self.ref, "role": "implementer",
                    "provider": "pool-a", "model": "engine.a", "effort": "high", "run_id": "worker-1",
                    "complexity": "hard", "risk": "high"}
        self.ledger.write_text(json.dumps(selected) + "\n")
        self.record("review-1", self.head, "--now", MID)
        recorded = json.loads(self.ledger.read_text().splitlines()[-1])
        self.assertEqual({k: recorded[k] for k in ("implementer_effort", "implementer_run", "complexity", "risk")},
                         {"implementer_effort": "high", "implementer_run": "worker-1", "complexity": "hard", "risk": "high"})
        with self.ledger.open("a") as stream:
            stream.write(json.dumps({**selected, "ts": LATE, "effort": "low", "run_id": "worker-2"}) + "\n")
        before = self.ledger.read_bytes()
        self.record("review-1", self.head, "--now", NOW)
        self.assertEqual(self.ledger.read_bytes(), before)

    def test_context_inherits_from_completion_without_selection_or_start(self):
        self.configure_target("- Repo-name: example\n- High risk: other.txt\n")
        row = {"event": "complete", "ts": EARLY, "repo": "example", "ref": self.ref,
               "provider": "pool-a", "model": "engine.a", "effort": "high", "run_id": "worker-1",
               "outcome": "ok", "complexity": "hard", "risk": "low"}
        self.ledger.write_text(json.dumps(row) + "\n")
        self.record("review-1", self.head, "--now", MID)
        recorded = json.loads(self.ledger.read_text().splitlines()[-1])
        self.assertEqual({key: recorded[key] for key in ("implementer_effort", "implementer_run", "complexity", "risk")},
                         {"implementer_effort": "high", "implementer_run": "worker-1", "complexity": "hard", "risk": "low"})
        self.assertFalse(self.ledger.with_name(self.ledger.name + ".compare-cache.json").exists())

    def test_cli_logs_review_then_runless_completion_as_one_attempt(self):
        log = ("--repo-dir", str(self.checkout), "--ref", self.ref, "--ledger", str(self.ledger))
        selection = ("--provider", "pool-a", "--model", "engine-a", "--effort", "high", "--complexity", "standard",
                     "--risk", "low", "--run-id", "worker-1")
        self.cli("log", "--event", "select", *log, *selection, "--now", EARLY)
        self.record("review-1", self.head, "--now", MID)
        self.cli("log", "--event", "complete", "--outcome", "ok", *log, "--now", "2026-11-20T20:20:00Z")
        completion = json.loads(self.ledger.read_text().splitlines()[-1])
        self.assertEqual(completion["event"], "complete")
        self.assertNotIn("run_id", completion)
        with self.ledger.open("a") as stream:
            stream.write(json.dumps(CompareAttempts.usage_row("worker-1", MID, 100, model="engine-a")) + "\n")

        output = self.cli("history", "--compare", "pool-a:engine-a@high,engine-b", "--ledger", str(self.ledger), "--now", NOW)
        self.assertIn("pool-a:engine-a@high: recorded 1; derived 0; first clean 1.00", output)
        self.assertIn("median wall min 15.00; p75 wall min 15.00; median tokens 110.00", output)

    def test_history_context_failure_warns_and_still_records_review(self):
        args = orch.build_parser().parse_args([
            "review-round", "--repo-dir", str(self.checkout), "--ref", self.ref, "--run-id", "review-1",
            "--result", "clean", "--evidence", "checks:green", "--implementer", "engine-a",
            "--reviewer", "pool-b:engine-b@high", "--catalog", str(self.catalog),
            "--assets", self.env["AGENT_ORCHESTRATION_ASSETS"], "--ledger", str(self.ledger),
            "--now", MID, *self.range,
        ])
        outcomes = orch._sibling_module("orch_outcomes")
        with mock.patch.object(outcomes, "review_context", side_effect=UnboundLocalError("fixture")):
            code, output = _run(orch.review_round_cmd, args)
        self.assertEqual(code, 0, output)
        self.assertIn("advisory: implementer history context unavailable", output)
        self.assertIn("ledger-check", output)
        recorded = json.loads(self.ledger.read_text().splitlines()[-1])
        self.assertEqual((recorded["event"], recorded["run_id"], recorded["result"]), ("review-round", "review-1", "clean"))
