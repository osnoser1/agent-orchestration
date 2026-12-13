"""Regression coverage for transient model capacity failures."""

import os
import json
from concurrent.futures import ThreadPoolExecutor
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
            ledger = orch.def_ledger(assets)
            _write(ledger, '{"event":"capacity"')
            rc, output = _run(orch.exhaust, _exh(assets, "claude", "Selected model is at capacity", model=model))
            self.assertEqual(rc, 0, output)
            self.assertIn("21:05:00", output)
            version = orch._ledger.installed_skill_version()
            rows = [row for _, row in orch._ledger.backend(ledger).iter_entries(strict=True)]
            self.assertEqual([(row["event"], row.get("skill_version")) for row in rows],
                             [("capacity", version), ("friction", version)])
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
        for message in ("at capacity", "OVERLOADED", "error 529", "HTTP 503", "temporarily unavailable", "high load", "BUSY UPSTREAM"):
            with self.subTest(message=message):
                self.assertTrue(module.is_capacity(orch, assets, message))
        for message in ("usage limit", "weekly limit", "rate limit resets in 1h", "quota exhausted, status 503",
                        "Usage limits reached; service overloaded", "rate_limit_error: overloaded",
                        "5-hour limit reached. Resets in 529 minutes", "weekly limits and HTTP 529",
                        "quotas reached; high load", "rate-limit exceeded; status 503", "529 minutes"):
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
            _run(orch.exhaust, _exh(ap, "claude", "status 503", model="claude-opus-5-5"))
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

    def test_concurrent_failures_share_one_step_and_run_ids_are_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            ap = os.path.join(tmp, "assets.yaml")
            ledger = os.path.join(tmp, "ledger.jsonl")
            _write(ap, "version: 1\nproviders:\n  - id: claude\n    status: ok\n")
            assets = orch._assets_at(ap)
            catalog = orch.load_catalog_with_local(orch.DEF_CATALOG, ap)
            capacity = orch._sibling_module("orch_capacity")
            now = orch.get_now("2026-11-20T21:00:00Z")
            def record(run):
                return capacity.record_capacity(orch, ledger, assets, catalog, "claude", "claude-opus-5-5", now, run)
            with ThreadPoolExecutor(max_workers=6) as pool:
                ends = list(pool.map(record, [f"run-{i}" for i in range(6)]))
            self.assertEqual({end.isoformat() for end in ends}, {"2026-11-20T21:05:00+00:00"})
            with open(ledger, encoding="utf-8") as stream:
                rows = [json.loads(line) for line in stream]
            self.assertEqual([row["step"] for row in rows], [0] * 6)
            during = orch.get_now("2026-11-20T21:01:00Z")
            end = capacity.record_capacity(orch, ledger, assets, catalog, "claude", "claude-opus-5-5", during, "run-0")
            self.assertEqual(end.isoformat(), "2026-11-20T21:05:00+00:00")
            self.assertEqual(len(list(orch._ledger.backend(ledger).iter_entries())), 6)
            later = orch.get_now("2026-11-20T21:06:00Z")
            end = capacity.record_capacity(orch, ledger, assets, catalog, "claude", "claude-opus-5-5", later, "run-0")
            self.assertEqual(end.isoformat(), "2026-11-20T21:16:00+00:00")
            self.assertEqual(len(list(orch._ledger.backend(ledger).iter_entries())), 7)

    def test_decay_and_out_of_order_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            ap = os.path.join(tmp, "assets.yaml")
            ledger = os.path.join(tmp, "ledger.jsonl")
            _write(ap, "version: 1\npreferences:\n  capacity:\n    decay_minutes: 30\nproviders:\n  - id: claude\n    status: ok\n")
            _run(orch.exhaust, _exh(ap, "claude", "overloaded", model="claude-opus-5-5"))
            orch._append_ledger(ledger, {"event": "complete", "ts": "2026-11-20T20:59:00Z", "provider": "claude",
                                         "model": "claude-opus-5-5", "outcome": "ok"})
            rc, output = _run(orch.select, _sel(ap, "claude:claude-opus-5-5", now="2026-11-20T21:01:00Z"))
            self.assertNotEqual(rc, 0, output)
            rc, output = _run(orch.exhaust, _exh(ap, "claude", "overloaded", model="claude-opus-5-5", now="2026-11-23T21:00:00Z"))
            self.assertEqual(rc, 0, output)
            self.assertIn("21:05:00", output)

    def test_compact_hold_reports_model_not_provider(self):
        with tempfile.TemporaryDirectory() as tmp:
            ap = os.path.join(tmp, "assets.yaml")
            _write(ap, "version: 1\nproviders:\n  - id: reserve\n    status: ok\n    policy: preserve\n")
            _run(orch.exhaust, _exh(ap, "reserve", "overloaded", model="gpt-6-2-sol"))
            rc, output = _run(orch.select, _sel(ap, "reserve:gpt-6-2-sol", complexity="standard", risk="low", full=False))
            self.assertEqual(rc, 4, output)
            self.assertIn("capacity backoff (5m remaining)", output)
            self.assertNotIn("provider exhausted", output)

    def test_decay_preference_is_validated(self):
        from tests._orch_test_support import _Args, CATALOG_PATH
        with tempfile.TemporaryDirectory() as tmp:
            ap = os.path.join(tmp, "assets.yaml")
            for bad in ("0", "-2", "false", "10081", '"soon"'):
                _write(ap, f"version: 1\npreferences:\n  capacity:\n    decay_minutes: {bad}\n")
                rc, output = _run(orch.check, _Args(assets=ap, catalog=CATALOG_PATH, lockfile=""))
                self.assertNotEqual(rc, 0, output)
                self.assertIn("capacity.decay_minutes", output)

    def test_late_appended_failure_with_earlier_timestamp_stays_cleared(self):
        with tempfile.TemporaryDirectory() as tmp:
            ap = os.path.join(tmp, "assets.yaml")
            ledger = os.path.join(tmp, "ledger.jsonl")
            _write(ap, "version: 1\nproviders:\n  - id: claude\n    status: ok\n")
            orch._append_ledger(ledger, {"event": "complete", "ts": "2026-11-20T21:04:00Z", "provider": "claude",
                                         "model": "claude-opus-5-5", "outcome": "ok"})
            orch._append_ledger(ledger, {"event": "capacity", "ts": "2026-11-20T21:00:00Z", "provider": "claude",
                                         "model": "claude-opus-5-5", "step": 0, "until": "2026-11-20T21:05:00Z"})
            rc, output = _run(orch.select, _sel(ap, "claude:claude-opus-5-5", now="2026-11-20T21:04:30Z"))
            self.assertEqual(rc, 0, output)

    def test_non_implementer_success_clears_capacity(self):
        with tempfile.TemporaryDirectory() as tmp:
            ap = os.path.join(tmp, "assets.yaml")
            ledger = os.path.join(tmp, "ledger.jsonl")
            _write(ap, "version: 1\nproviders:\n  - id: claude\n    status: ok\n")
            _run(orch.exhaust, _exh(ap, "claude", "overloaded", model="claude-opus-5-5"))
            orch._append_ledger(ledger, {"event": "complete", "role": "reviewer", "ts": "2026-11-20T21:01:00Z",
                                         "provider": "claude", "model": "claude-opus-5-5", "outcome": "ok"})
            rc, output = _run(orch.select, _sel(ap, "claude:claude-opus-5-5", now="2026-11-20T21:02:00Z"))
            self.assertEqual(rc, 0, output)

    def test_cached_history_keeps_calibration_and_capacity_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = os.path.join(tmp, "ledger.jsonl")
            rows = [
                {"event": "select", "ts": "2026-11-20T20:59:00Z", "provider": "claude", "model": "claude-opus-5-5",
                 "executed_model": "claude-opus-5-5", "verified": True},
                {"event": "review-round", "ts": "2026-11-20T20:59:30Z", "red_ci": True},
                {"event": "capacity", "ts": "2026-11-20T21:00:00Z", "provider": "claude",
                 "model": "claude-opus-5-5", "step": 0, "until": "2026-11-20T21:05:00Z"},
                {"event": "complete", "role": "reviewer", "ts": "2026-11-20T21:01:00Z", "provider": "claude",
                 "model": "claude-opus-5-5", "outcome": "ok"},
            ]
            for row in rows:
                orch._append_ledger(ledger, row)
            history = orch._sibling_module("orch_selection_history")
            cold = history.ranking_rows(orch, ledger)
            self.assertEqual(history.ranking_rows(orch, ledger), cold)
            values = [row for _, row in cold]
            self.assertTrue(values[0]["verified"])
            self.assertEqual(values[0]["executed_model"], "claude-opus-5-5")
            self.assertTrue(values[1]["red_ci"])
            self.assertEqual([row["event"] for row in values[2:]], ["capacity", "capacity-success"])
            self.assertGreaterEqual(history._SUMMARY_FORMAT, 7)

    def test_short_status_codes_are_capacity_and_quota_wins(self):
        module = orch._sibling_module("orch_capacity")
        for message in ("503", "529", "503 Service Unavailable", "service unavailable", "HTTP/1.1 503 upstream"):
            with self.subTest(message=message):
                self.assertTrue(module.is_capacity(orch, {}, message))
        for message in ("5-hour limit reached. Resets in 529 minutes", "usage limits reached: 503"):
            with self.subTest(message=message):
                self.assertFalse(module.is_capacity(orch, {}, message))

    def test_unreadable_ledger_rejects_capacity_write(self):
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            ap = os.path.join(tmp, "assets.yaml")
            ledger = Path(tmp, "ledger.jsonl")
            _write(ap, "version: 1\nproviders:\n  - id: claude\n    status: ok\n")
            content = b'{"event":"complete","note":"\xff"}\n'
            ledger.write_bytes(content)
            rc, output = _run(orch.exhaust, _exh(ap, "claude", "overloaded", model="claude-opus-5-5"))
            self.assertEqual(rc, 1, output)
            self.assertIn("restore access", output)
            self.assertEqual(ledger.read_bytes(), content)

    def test_overlay_skips_expired_and_builds_one_catalog_index(self):
        from unittest import mock
        module = orch._sibling_module("orch_capacity")
        now = orch.get_now("2026-11-20T21:00:00Z")
        catalog = orch.load_file(orch.DEF_CATALOG)
        expired = {"event": "capacity", "ts": "2026-11-20T20:00:00Z", "until": "2026-11-20T20:05:00Z",
                   "provider": "claude", "model": "claude-opus-5-5"}
        completions = [{"event": "complete", "ts": "2026-11-20T20:30:00Z", "provider": "claude",
                        "model": "claude-opus-5-5", "outcome": "ok"} for _ in range(1000)]
        rows = list(enumerate([expired, *completions]))
        with mock.patch.object(module, "identity", wraps=module.identity) as identify:
            self.assertEqual(module.overlay(orch, {"providers": []}, catalog, "unused", now, rows=rows), {"providers": []})
            self.assertEqual(identify.call_count, 0)
        rows[0][1]["ts"] = "2026-11-20T21:00:00Z"
        rows[0][1]["until"] = "2026-11-20T21:05:00Z"
        with (mock.patch.object(orch, "_catalog_model_resolver", wraps=orch._catalog_model_resolver) as resolver,
              mock.patch.object(module, "identity", wraps=module.identity) as identify):
            module.overlay(orch, {"providers": []}, catalog, "unused", now, rows=rows)
            self.assertEqual(resolver.call_count, 1)
            self.assertEqual(identify.call_count, 1)
