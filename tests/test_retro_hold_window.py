"""Compare retained cap holds with the original append-per-retry ledger."""

import random
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests._orch_test_support import orch
from tests._isolation import isolate_module

setUpModule = isolate_module

orch_retro = orch._sibling_module("orch_retro")

DAY = timedelta(days=1)
START = datetime(2026, 12, 1, tzinfo=timezone.utc)


def entry(event, ref, stamp, severity="P3"):
    return {"event": event, "repo": "example", "ref": ref, "ts": stamp.isoformat(), "severity": severity}


def base_latest(events, now):
    # The pre-dedupe reader took the last ledger row per ref within 24 h.
    latest = {}
    for row in events:
        if now - DAY < datetime.fromisoformat(row["ts"]) <= now:
            latest[row["ref"]] = row
    return latest


class TestRetroHoldWindow(unittest.TestCase):
    def test_dedupe_is_bounded_and_renews_on_severity_change(self):
        events = []
        ledger = Mock()
        with patch.object(orch, "_append_ledger", ledger):
            for minute, severity in ((0, "P3"), (59, "P3"), (60, "P3"), (61, "P1"), (62, "P1")):
                now = START + timedelta(minutes=minute)
                hold = entry("dispatch-hold", "#1", now, severity)
                orch_retro._record_retro_hold(orch, "ledger", events, hold, now, 60)
            self.assertEqual([(row["ts"], row["severity"]) for row in events],
                             [(START.isoformat(), "P3"),
                              ((START + timedelta(hours=1)).isoformat(), "P3"),
                              ((START + timedelta(minutes=61)).isoformat(), "P1")])
            self.assertEqual(ledger.call_count, 3)

    def test_shorter_policy_preserves_retries_covered_by_the_recorded_window(self):
        events = []
        with patch.object(orch, "_append_ledger"):
            for minutes, at in ((60, START), (60, START + timedelta(minutes=59))):
                hold = entry("dispatch-hold", "#1", at)
                orch_retro._record_retro_hold(orch, "ledger", events, hold, at, minutes)
            now = START + DAY + timedelta(minutes=30)
            orch_retro._record_retro_hold(orch, "ledger", events, entry("dispatch-hold", "#2", now), now, 0)
        self.assertEqual(len(events), 2)
        for at, expected in ((now, {"#1", "#2"}), (START + DAY + timedelta(hours=1), {"#2"})):
            visible = orch_retro._recent_retro_dispatches(orch, events, at, include_retained_holds=True)
            self.assertEqual({row["ref"] for row in visible}, expected)

    def test_randomized_held_lists_include_base_across_the_rolling_window(self):
        rng = random.Random(324)
        suppressed = crossed = 0
        args = SimpleNamespace(closed_issue=["#11"])
        with patch.object(orch, "_append_ledger", lambda *_: None), patch.object(orch, "_FULL", True):
            for sequence in range(1800):
                count, windows = 0, (0, 15, 60, 240, 1440)
                base, retained = [], []
                now, initial = START, START
                cap = rng.randrange(1, 5)
                for _ in range(70):
                    now += timedelta(minutes=rng.choice((1, 3, 5, 15, 30, 55, 180, 480)))
                    stamp = now - timedelta(hours=rng.choice((0, 0, 0, 12, 26))) if sequence % 4 == 0 else now
                    ref = f"#{rng.randrange(1, 12)}"
                    severity = rng.choice(("P0", "P1", "P2", "P3", "P3"))
                    event = self.dispatch_event(base, now, ref, cap, rng.randrange(9) == 0)
                    row = entry(event, ref, stamp if event != "dispatch-hold" else now, severity)
                    base.append(row)
                    if event != "dispatch-hold":
                        retained.append(row)
                        continue
                    orch_retro._record_retro_hold(orch, "ledger", retained, row, now, rng.choice(windows))
                    recent = {e["ref"]: e for e in base
                              if e["event"] == "dispatch" and now - DAY < datetime.fromisoformat(e["ts"]) <= now}
                    visible = self.assert_includes_base(sequence, args, base, retained, recent, now)
                    count += visible if now - initial > DAY else 0
                crossed += bool(count)
                suppressed += len(base) - len(retained)
        self.assertGreaterEqual(crossed, 1500)
        self.assertGreaterEqual(suppressed, 1500)

    def assert_includes_base(self, sequence, args, base, retained, recent, now):
        expected = {ref: row["severity"] for ref, row in base_latest(base, now).items()
                    if row["event"] == "dispatch-hold" and ref not in recent and ref not in args.closed_issue}
        if len(expected) > 1:
            shown = orch_retro._retro_held_groups(orch, args, retained, recent, now)
            entries = dict(term.removesuffix(")").split(" (") for term in shown.split(", ") if term)
            self.assertTrue(expected.keys() <= entries.keys(), (sequence, now, expected, shown))
            if sequence % 4:
                self.assertEqual(expected, {ref: entries[ref] for ref in expected}, (sequence, now, shown))
        return len(expected) > 1

    @staticmethod
    def dispatch_event(events, now, ref, cap, exempt):
        if exempt:
            return "dispatch-exempt"
        counted = {row["ref"] for row in events
                   if row["event"] == "dispatch" and now - DAY < datetime.fromisoformat(row["ts"]) <= now}
        return "dispatch" if ref in counted or len(counted) < cap else "dispatch-hold"
