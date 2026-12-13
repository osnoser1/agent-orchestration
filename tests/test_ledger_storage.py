"""Reversible JSONL layouts and ordered, byte-identical reader results."""

import json
import multiprocessing
import os
from pathlib import Path
import random
import tempfile
from time import monotonic
import unittest

from tests._concurrency_fixture import Fixture, NOW, RECOVERY_TIMEOUT, isolate_concurrency, processes, receive, row
from tests._orch_test_support import orch

setUpModule = isolate_concurrency
ledger = orch._ledger


def usage(key):
    return dict(event="usage", run_key=key, role="implementer", observed_at=NOW, ts=NOW, repo="old")


def read(path):
    return b"".join(json.dumps([pos, record], separators=(",", ":")).encode() + b"\n"
                    for pos, record in orch._ledger_entries(path, strict=True))


def split_writer(path, barrier, index):
    with ledger.ledger_settings(layout="split", rotate_bytes=512, usage_rotate_bytes=384):
        barrier.wait(RECOVERY_TIMEOUT)
        for n in range(6):
            key = f"{index}-{n}"
            orch._append_ledger(path, row(key), ("event", "ref"))
            orch._append_usage(path, [(usage(key), False), (usage("shared"), False)], 100, NOW)


class TestStorage(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.fixture = Fixture(Path(tmp.name) / "fixture")
        self.path = self.fixture.ledger
        self.telemetry = Path(str(self.path) + ".usage.jsonl")

    def layout(self, layout):
        self.fixture.assets.write_text(f"preferences:\n  ledger:\n    layout: {layout}\n", encoding="utf-8")

    def log(self, ref):
        self.fixture.cli("log", "--event", "friction", "--ref", ref, "--repo", "example", "--note", "test")

    def test_lazy_switch_and_rollback(self):
        self.path.write_bytes(b'invalid\n{"event":"usage","run_key":"legacy"}\n')
        original = self.path.read_bytes()
        self.layout("split")
        self.fixture.cli("history")
        self.assertEqual(self.path.read_bytes(), original)
        self.log("first")
        self.assertEqual(Path(str(self.path) + ".archive-0000000000000001").read_bytes(), original)
        with ledger.ledger_settings(layout="split"):
            self.assertEqual(orch._append_usage(self.path, [(usage("new"), False)], 2, NOW)[0], 1)
        before = read(self.path)
        self.layout("single")
        self.log("last")
        self.assertTrue(read(self.path).startswith(before))
        self.assertEqual(orch._append_usage(self.path, [(usage("new"), False)], 3, NOW)[:2], (0, 1))
        self.assertEqual(orch._append_usage(self.path, [(usage("third"), False)], 3, NOW)[0], 1)
        self.assertIn(b'"third"', self.path.read_bytes())
        self.assertNotIn(b'"third"', self.telemetry.read_bytes())

    def test_random_interleavings_match_single_bytes(self):
        rng = random.Random(594)
        single = self.fixture.root / "control"
        for path in (single, self.path):
            path.write_bytes(b'\nnull\n{"event":"usage","run_key":"old"}\n')
        for i in range(125):
            record = rng.choice([row(str(i)), usage(str(i)), dict(event="quota-sample", ts=NOW, n=i)])
            for path, layout in ((single, "single"), (self.path, "single" if i % 17 < 4 else "split")):
                with ledger.ledger_settings(layout=layout, rotate_bytes=580, usage_rotate_bytes=350):
                    orch._append_ledger(path, record)
            if i % 10 == 4:
                self.assertEqual(read(single), read(self.path))
        self.assertTrue(list(self.fixture.root.glob("ledger.jsonl.usage.jsonl.archive-*")))
        self.assertEqual(read(single), read(self.path))
        history = orch._sibling_module("orch_selection_history")
        for backlog in (True, False):
            def ranked(path, backlog=backlog):
                observed = {} if not backlog else None
                return (list(history.ranking_rows(orch, path, backlog=backlog, usage=observed,
                                                  usage_until=orch.get_now(NOW))), observed)
            self.assertEqual(ranked(single), ranked(self.path))

    def test_backend_shard_and_query_contract(self):
        from datetime import timedelta
        now = orch.get_now(NOW)
        with ledger.ledger_settings(layout="split"):
            store = ledger.backend(self.path)
            store.append_decision({**row("mine"), "idempotency_key": "once"})
            store.append_usage([(usage("u"), False)], 5, NOW)
            self.assertTrue(store.has_idempotency_key("once"))
            self.assertEqual(list(store.query_ref("mine")), list(store.iter_decisions()))
            self.assertEqual(len(list(store.query_window(now, now + timedelta(seconds=1)))), 2)
            self.assertFalse(list(store.query_window(now - timedelta(seconds=1), now)))
            with self.assertRaisesRegex(ValueError, "shard"):
                store.append_decision(row("bad"), shard="peer")
            with self.assertRaisesRegex(ValueError, "shard"):
                list(store.iter_entries(shard="peer"))

    def test_every_writer_repairs_tails_and_stamps_version(self):
        now = orch.get_now(NOW)
        capacity = orch._sibling_module("orch_capacity")
        for layout in ("single", "split"):
            path = self.fixture.root / layout
            with self.subTest(layout=layout), ledger.ledger_settings(layout=layout):
                orch._append_ledger(path, row("seed"))
                store = ledger.backend(path)
                target = Path(store.usage) if layout == "split" else path

                def tear(file):
                    with file.open("ab") as stream:
                        stream.write(b'{"event":"partial"')

                tear(path)
                orch._append_ledger(path, row("second"), companion={"event": "friction"})
                tear(path)
                self.assertIsNone(orch._append_quality_claims(path, [{"event": "stalled-tick"}]))
                tear(path)
                pending = {"one": dict(event="friction", failure_class="unapproved-fast-tier", thread_key="one")}
                self.assertEqual(orch._append_tier_friction(path, pending), {"one"})
                self.assertEqual(orch._append_tier_friction(path, pending), set())
                tear(path)
                capacity.record_capacity(orch, path, {}, {}, "provider", "model", now)
                tear(target)
                orch._append_usage(path, [(usage("key"), False)], 10, NOW)
                tear(target)
                sample = dict(provider="provider", window="day", used_percent=10)
                for _ in range(2):
                    ledger.append_quota_samples(orch, path, [sample], now, 15)
                rows = [entry for _, entry in store.iter_entries(strict=True)]
                self.assertEqual([r["event"] for r in rows], ["select", "select", "friction", "stalled-tick",
                                                             "friction", "capacity", "usage", "quota-sample"])
                self.assertEqual({r["skill_version"] for r in rows}, {ledger.installed_skill_version()})
                if layout == "split":
                    self.assertNotIn(b'"event":"usage"', path.read_bytes())
                    self.assertNotIn(b'"quota-sample"', path.read_bytes())
                    self.assertNotIn(b'"capacity"', target.read_bytes())

    def test_migrate_aliases_and_dedup_across_archives(self):
        with ledger.ledger_settings(layout="split", rotate_bytes=1, usage_rotate_bytes=1):
            for key in ("a", "b"):
                orch._append_ledger(self.path, row(key, "old"))
                orch._append_usage(self.path, [(usage(key), False)], 3, NOW)
            reports = orch._sibling_module("orch_ledger_reports")
            self.assertEqual(reports._migrate_ledger(orch, self.path, {"old": "new"}), 4)
            self.assertEqual({e["repo"] for _, e in orch._ledger_entries(self.path)}, {"new"})
            self.assertFalse(orch._append_ledger(self.path, row("a", "new"), ("event", "ref", "repo")))
            batch = [(usage(key), False) for key in ("a", "b", "c", "c", "d")]
            self.assertEqual(orch._append_usage(self.path, iter(batch), 3, NOW), (1, 2, 1, 0, 0, True))
            self.assertEqual(len(list(orch._ledger_entries(self.path))), 5)

    def test_revision_conflict_rechecks_one_shot_usage_input_outside_lock(self):
        from contextlib import contextmanager
        from unittest.mock import patch
        from tests._concurrency_fixture import LockMetrics

        with ledger.ledger_settings(layout="split"):
            orch._append_ledger(self.path, row("seed"))
            metrics = LockMetrics()
            lock = ledger._file_lock
            interrupted = False

            @contextmanager
            def race(path):
                nonlocal interrupted
                if not interrupted:
                    interrupted = True
                    orch._append_usage(self.path, [(usage("late"), False)], 1, NOW)
                with lock(path):
                    yield

            with patch.object(ledger, "_file_lock", race), metrics.measure():
                result = orch._append_usage(self.path, iter([(usage("late"), True)]), 1, NOW)
            self.assertEqual(result, (0, 1, 0, 0, 0, False))
            self.assertEqual(metrics.scanned, {})
            self.assertEqual({name for name, _, _ in metrics.samples}, {"ledger.jsonl.usage.jsonl.lock"})
            self.assertEqual(len(list(orch._ledger_entries(self.path))), 2)

    def test_escaped_keys_and_exact_limit_after_conservative_line_count(self):
        self.path.write_bytes(b'null\n{"event":"usage","run_key":"k\\u0031"}\n')
        ledger._rotate_ledger(self.path, 1)
        with ledger.ledger_settings(layout="split"):
            self.assertFalse(orch._append_ledger(self.path, usage("k1"), ("run_key",), dedup_events={"usage"}))
            self.assertEqual(orch._append_usage(self.path, [(usage("k1"), False)], 2, NOW)[:2], (0, 1))
            self.assertEqual(orch._append_usage(self.path, [(usage("k2"), False)], 2, NOW)[0], 1)
            self.assertTrue(orch._append_usage(self.path, [(usage("k3"), False)], 2, NOW)[-1])

    def test_multirow_rotation_and_disabled_limits(self):
        batch = [(usage(str(index)), False) for index in range(5)]
        for limit in (0, 1):
            path = self.fixture.root / f"batch-{limit}"
            with ledger.ledger_settings(layout="split", usage_rotate_bytes=limit):
                self.assertEqual(orch._append_usage(path, batch, 5, NOW)[0], 5)
                self.assertEqual(len(ledger._ledger_archives(ledger.backend(path).usage)), 4 if limit else 0)
                self.assertEqual([e["run_key"] for _, e in orch._ledger_entries(path)], list("01234"))

    @unittest.skipUnless(os.name == "posix", "requires POSIX process fixtures")
    def test_split_writers_rotate_and_preserve_order(self):
        writers = 8
        barrier = multiprocessing.get_context("fork").Barrier(writers)
        with processes(split_writer, [(self.path, barrier, i) for i in range(writers)]) as children:
            deadline = monotonic() + RECOVERY_TIMEOUT
            for _, channel in children:
                receive(channel, deadline)
        records = [r for _, r in orch._ledger_entries(self.path, strict=True, validate=True)]
        refs = [r["ref"] for r in records if r["event"] == "select"]
        self.assertCountEqual(refs, [f"{i}-{n}" for i in range(writers) for n in range(6)])
        self.assertCountEqual([r["run_key"] for r in records if r["event"] == "usage"], ["shared", *refs])
        seen = {"shared"}
        for record in records:
            if record["event"] == "select":
                seen.add(record["ref"])
            else:
                self.assertIn(record["run_key"], seen)

    def test_alias_migration_detects_a_concurrent_append(self):
        from contextlib import contextmanager
        from unittest.mock import patch
        reports = orch._sibling_module("orch_ledger_reports")
        orch._append_ledger(self.path, row("before", "old"))
        stage = reports._migrate_ledger_segment

        @contextmanager
        def racing(*args):
            with stage(*args) as staged:
                orch._append_ledger(self.path, row("after", "old"))
                yield staged

        with patch.object(reports, "_migrate_ledger_segment", racing), self.assertRaisesRegex(OSError, "changed"):
            reports._migrate_ledger(orch, self.path, {"old": "new"})
        self.assertEqual([r["ref"] for _, r in orch._ledger_entries(self.path)], ["before", "after"])
        self.assertFalse(list(self.fixture.root.glob(".orch-*")))
