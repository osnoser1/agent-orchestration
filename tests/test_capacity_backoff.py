"""Regression coverage for transient model capacity failures."""

import os
import tempfile
import unittest

from tests._isolation import isolate_module
from tests._orch_test_support import _exh, _run, _sel, _write, orch

setUpModule = isolate_module


class CapacityBackoffTests(unittest.TestCase):
    def test_capacity_holds_only_the_affected_model_and_expires(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets = os.path.join(tmp, "assets.yaml")
            _write(assets, "version: 1\nproviders:\n  - id: claude\n    status: ok\n")
            model = "claude-opus-5-5"
            rc, output = _run(orch.exhaust, _exh(assets, "claude", "Selected model is at capacity", model=model))
            self.assertEqual(rc, 0, output)
            self.assertIn("21:05:00", output)
            rc, output = _run(orch.select, _sel(assets, "claude:claude-opus-5-5,claude:claude-sonnet-5-5"))
            self.assertIn("capacity", output.lower())
            self.assertNotIn("provider exhausted", output.lower())
            rc, output = _run(orch.select, _sel(assets, "claude:claude-opus-5-5", now="2026-11-20T21:05:01Z"))
            self.assertEqual(rc, 0, output)

    def test_backoff_steps_cap_and_success_reset(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets = os.path.join(tmp, "assets.yaml")
            ledger = os.path.join(tmp, "ledger.jsonl")
            _write(assets, "version: 1\nproviders:\n  - id: claude\n    status: ok\n")
            for minute, end in ((0, "21:05:00"), (6, "21:16:00"), (17, "21:37:00"), (38, "21:58:00")):
                args = _exh(assets, "claude", "overloaded", model="claude-opus-5-5", now=f"2026-11-20T21:{minute:02d}:00Z")
                rc, output = _run(orch.exhaust, args)
                self.assertEqual(rc, 0, output)
                self.assertIn(end, output)
            orch._append_ledger(ledger, {"event": "complete", "ts": "2026-11-20T21:59:00+00:00",
                                         "provider": "claude", "model": "claude-opus-5-5", "outcome": "ok"})
            rc, output = _run(orch.exhaust, _exh(assets, "claude", "overloaded", model="claude-opus-5-5",
                                                 now="2026-11-20T22:00:00Z"))
            self.assertEqual(rc, 0, output)
            self.assertIn("22:05:00", output)

    def test_classification_patterns_and_quota_reset(self):
        module = orch._sibling_module("orch_capacity")
        assets = {"preferences": {"capacity": {"patterns": ["busy upstream"]}}}
        for message in ("at capacity", "OVERLOADED", "529", "503", "temporarily unavailable", "high load", "BUSY UPSTREAM"):
            with self.subTest(message=message):
                self.assertTrue(module.is_capacity(orch, assets, message))
        for message in ("usage limit", "weekly limit", "rate limit resets in 1h", "quota exhausted, 503"):
            with self.subTest(message=message):
                self.assertFalse(module.is_capacity(orch, assets, message))
        with tempfile.TemporaryDirectory() as tmp:
            ap = os.path.join(tmp, "assets.yaml")
            _write(ap, "version: 1\nproviders:\n  - id: claude\n    status: ok\n")
            rc, output = _run(orch.exhaust, _exh(ap, "claude", "weekly limit", model="claude-opus-5-5"))
            self.assertEqual(rc, 0, output)
            self.assertIn("22:00:00", output)
            self.assertIn("+1h default", output)

    def test_custom_steps_determinism_and_missing_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            ap = os.path.join(tmp, "assets.yaml")
            _write(ap, "version: 1\npreferences:\n  capacity:\n    backoff_minutes: [2, 7]\n    patterns: [busy upstream]\nproviders:\n  - id: claude\n    status: ok\n")
            rc, output = _run(orch.exhaust, _exh(ap, "claude", "busy upstream"))
            self.assertEqual(rc, 1, output)
            self.assertIn("--model", output)
            for minute, end in ((0, "21:02:00"), (3, "21:10:00"), (11, "21:18:00")):
                rc, output = _run(orch.exhaust, _exh(ap, "claude", "busy upstream", model="claude-opus-5-5", now=f"2026-11-20T21:{minute:02d}:00Z"))
                self.assertEqual(rc, 0, output)
                self.assertIn(end, output)
            rc, output = _run(orch.select, _sel(ap, "claude:claude-opus-5-5", now="2026-11-20T21:12:00Z"))
            self.assertIn("6m remaining", output)
            self.assertNotEqual(rc, 0, output)

    def test_shared_group_keeps_other_model_available_and_success_clears(self):
        with tempfile.TemporaryDirectory() as tmp:
            ap = os.path.join(tmp, "assets.yaml")
            ledger = os.path.join(tmp, "ledger.jsonl")
            _write(ap, "version: 1\nproviders:\n  - id: claude\n    status: ok\n    groups:\n      - name: shared\n        models: [claude-opus-5-5, claude-sonnet-5-5]\n        status: ok\n")
            _run(orch.exhaust, _exh(ap, "claude", "503", model="claude-opus-5-5"))
            rc, output = _run(orch.select, _sel(ap, "claude:claude-sonnet-5-5", complexity="standard", risk="low"))
            self.assertEqual(rc, 0, output)
            orch._append_ledger(ledger, {"event": "complete", "ts": "2026-11-20T21:01:00+00:00", "provider": "claude",
                                         "model": "claude-opus-5-5", "outcome": "ok"})
            rc, output = _run(orch.select, _sel(ap, "claude:claude-opus-5-5", now="2026-11-20T21:02:00Z"))
            self.assertEqual(rc, 0, output)

    def test_future_rows_and_failed_completion_do_not_clear_capacity(self):
        with tempfile.TemporaryDirectory() as tmp:
            ap = os.path.join(tmp, "assets.yaml")
            ledger = os.path.join(tmp, "ledger.jsonl")
            _write(ap, "version: 1\nproviders:\n  - id: claude\n    status: ok\n")
            _run(orch.exhaust, _exh(ap, "claude", "overloaded", model="claude-opus-5-5"))
            orch._append_ledger(ledger, {"event": "complete", "ts": "2026-11-20T21:01:00+00:00", "provider": "claude",
                                         "model": "claude-opus-5-5", "outcome": "quota"})
            orch._append_ledger(ledger, {"event": "complete", "ts": "2026-11-20T21:04:00+00:00", "provider": "claude",
                                         "model": "claude-opus-5-5", "outcome": "ok"})
            rc, output = _run(orch.select, _sel(ap, "claude:claude-opus-5-5", now="2026-11-20T21:02:00Z"))
            self.assertNotEqual(rc, 0, output)
            self.assertIn("3m remaining", output)
            rc, output = _run(orch.select, _sel(ap, "claude:claude-opus-5-5", now="2026-11-20T21:04:30Z"))
            self.assertEqual(rc, 0, output)

    def test_capacity_without_preexisting_assets_is_still_enforced(self):
        with tempfile.TemporaryDirectory() as tmp:
            ap = os.path.join(tmp, "assets.yaml")
            rc, output = _run(orch.exhaust, _exh(ap, "claude", "overloaded", model="claude-opus-5-5"))
            self.assertEqual(rc, 0, output)
            rc, output = _run(orch.select, _sel(ap, "claude:claude-opus-5-5"))
            self.assertNotEqual(rc, 0, output)
            self.assertIn("capacity backoff", output)

    def test_quota_with_reset_keeps_parsed_reset(self):
        with tempfile.TemporaryDirectory() as tmp:
            ap = os.path.join(tmp, "assets.yaml")
            _write(ap, "version: 1\nproviders:\n  - id: claude\n    status: ok\n")
            rc, output = _run(orch.exhaust, _exh(ap, "claude", "usage limit resets in 3h", model="claude-opus-5-5"))
            self.assertEqual(rc, 0, output)
            self.assertIn("2026-11-21T00:00:00", output)
            self.assertNotIn("+1h default", output)

    def test_unstamped_followup_refresh_keeps_capacity_hold(self):
        with tempfile.TemporaryDirectory() as tmp:
            ap = os.path.join(tmp, "assets.yaml")
            _write(ap, "version: 1\nproviders:\n  - id: claude\n    status: ok\nfollowups:\n  - kind: resume\n    ref: example\n    needs: T4\n")
            _run(orch.exhaust, _exh(ap, "claude", "overloaded", model="claude-opus-5-5"))
            rc, output = _run(orch.select, _sel(ap, "claude:claude-opus-5-5", ref="example"))
            self.assertNotEqual(rc, 0, output)
            self.assertIn("capacity backoff", output)
