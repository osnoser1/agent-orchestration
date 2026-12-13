"""Exercise probe history with fake provider readings."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests._isolation import isolate_module
from tests._orch_test_support import _probe, _run, orch

setUpModule = isolate_module


class QuotaSampleTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.assets = Path(temp.name) / "assets.yaml"
        self.ledger = self.assets.with_name("ledger.jsonl")

    def probe(self, minute, percent, reset="2026-11-21T00:00:00Z"):
        args = _probe(str(self.assets), now=f"2026-11-20T21:{minute:02}:00Z", provider="codex")
        result = {"used_percent": percent, "window": "5h", "resets_at": reset}
        with patch.object(orch, "probe_codex", return_value=(result, None)) as prober:
            rc, out = _run(orch.probe, args)
        self.assertEqual(rc, 0, out)
        prober.assert_called_once()

    def samples(self):
        return [row for _, row in orch._ledger.backend(str(self.ledger)).iter_entries() if row["event"] == "quota-sample"]

    def test_throttle_compares_last_written_reading_and_reset(self):
        self.assets.write_text("providers:\n  - id: codex\n    probe: {kind: codex}\n")
        self.probe(0, 20.1)
        self.probe(1, 21.9)
        self.assertEqual([row["used_percent"] for row in self.samples()], [20.1])
        self.probe(2, 22.1)
        self.probe(3, 22.1, "2026-11-21T01:00:00Z")
        self.probe(18, 22.1, "2026-11-21T01:00:00Z")
        self.assertEqual([row["used_percent"] for row in self.samples()], [20.1, 22.1, 22.1, 22.1])

    def test_informational_window_is_marked_and_throttled_separately(self):
        self.assets.write_text("providers:\n  - id: codex\n    probe: {kind: codex}\n")
        for minute, percent in ((0, 30), (1, 32)):
            primary = {"window": "weekly", "used_percent": percent}
            result = {**primary, "windows": [primary, {**primary, "used_percent": percent + 1, "informational": True}]}
            args = _probe(str(self.assets), now=f"2026-11-20T21:{minute:02}:00Z", provider="codex")
            with patch.object(orch, "probe_codex", return_value=(result, None)):
                rc, out = _run(orch.probe, args)
            self.assertEqual(rc, 0, out)
        self.assertEqual([(row["used_percent"], row.get("informational")) for row in self.samples()],
                         [(30, None), (31, True), (32, None), (33, True)])

    def audit(self, command, *options):
        args = ["orch.py", command, "--assets", str(self.assets), "--ledger", str(self.ledger),
                "--now", "2026-11-20T21:05:00Z", *options]
        with patch("sys.argv", args):
            rc, out = _run(lambda _: orch.main(), None)
        self.assertEqual(rc, 0, out)
        return out

    def test_probe_samples_do_not_create_ledger_or_retro_gaps(self):
        self.assets.write_text("providers:\n  - id: codex\n    probe: {kind: codex}\n")
        retro = self.audit("retro-check", "--repo", "example")
        self.probe(0, 20)
        self.assertIn("ok: no ledger gaps found", self.audit("ledger-check"))
        self.assertEqual(self.audit("retro-check", "--repo", "example"), retro)

    def test_probe_samples_do_not_change_daily_counts(self):
        self.assets.write_text("preferences: {ledger: {daily_min_baseline_rows: 1, daily_timezone: UTC}}\n"
                               "providers:\n  - id: codex\n    probe: {kind: codex}\n")
        row = {"event": "revert", "repo": "example", "ref": "item", "ts": "2026-11-19T21:00:00Z"}
        self.ledger.write_text(json.dumps(row) + "\n")
        before = self.audit("ledger-check")
        self.assertIn("daily total drop for all repos: 1 -> 0", before)
        self.probe(0, 20)
        self.assertEqual(self.audit("ledger-check"), before)

    def test_reset_jitter_keeps_sample_throttled(self):
        self.assets.write_text("providers:\n  - id: codex\n    probe: {kind: codex}\n")
        self.probe(0, 20)
        self.probe(1, 20, "2026-11-21T00:00:00.003Z")
        self.probe(2, 20, "2026-11-21T00:01:00Z")
        self.assertEqual(len(self.samples()), 1)
        self.probe(3, 20, "2026-11-21T00:01:00.001Z")
        self.assertEqual(len(self.samples()), 2)

    def test_throttle_uses_bounded_active_ledger_tail(self):
        self.assets.write_text("providers:\n  - id: codex\n    probe: {kind: codex}\n")
        self.probe(0, 20)
        with self.ledger.open("a") as ledger:
            ledger.write(json.dumps({"event": "usage", "padding": "x" * orch._ledger._QUOTA_SAMPLE_TAIL_BYTES}) + "\n")
        self.probe(1, 20)
        self.probe(2, 20)
        self.assertEqual(len(self.samples()), 2)

    def test_custom_interval(self):
        self.assets.write_text("preferences: {ledger: {quota_sample_min_minutes: 1}}\n"
                               "providers:\n  - id: codex\n    probe: {kind: codex}\n")
        self.probe(0, 20)
        self.probe(1, 20)
        self.assertEqual(len(self.samples()), 2)

    def test_unsaved_probe_leaves_no_ledger(self):
        self.probe(0, 20)
        self.assertFalse(self.assets.exists())
        self.assertFalse(self.ledger.exists())

    def test_revert_note_uses_friction_redaction(self):
        note = 'Use /private/account/file API_KEY=private-value prompt="private prompt"'
        ledger = str(self.ledger)
        for event in ("friction", "revert"):
            args = ["orch.py", "log", "--event", event, "--repo", "example", "--ref", "item",
                    "--ledger", ledger, "--assets", str(self.assets), "--note", note]
            if event == "revert":
                args += ["--pr-head", "a" * 40, "--revert-sha", "b" * 40]
            with patch("sys.argv", args):
                rc, out = _run(lambda _: orch.main(), None)
            self.assertEqual(rc, 0, out)
        friction, revert = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        self.assertEqual(revert["note"], friction["note"])
        self.assertNotIn("private", revert["note"])
        self.assertEqual((revert["pr_head"], revert["revert_sha"]), ("a" * 40, "b" * 40))
