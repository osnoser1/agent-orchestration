"""Compare ledger attempts with exact historical joins."""

import json
from pathlib import Path
import tempfile
import unittest

from tests._isolation import isolate_module
from tests._orch_test_support import _run, orch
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
        return self.module._evidence(orch, self.ledger, {"old": "demo"}, orch.get_now(NOW))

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
            {"event": "select-receipt", **selection},
            {"event": "select", **selection, "ts": MID, "worker_run": "worker-1",
             "effective": "pool-b:engine-b@low"},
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
                    "provider": "pool-a", "model": "engine-a", "effort": "high", "run_id": "worker-1",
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
