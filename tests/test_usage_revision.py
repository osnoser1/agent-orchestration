"""Interleavings between optimistic usage reads and ledger writers."""

from contextlib import ExitStack
import json
import multiprocessing
import os
from pathlib import Path
import tempfile
from time import monotonic
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from tests._concurrency_fixture import NOW, RECOVERY_TIMEOUT, isolate_concurrency, processes, receive, row
from tests.test_ledger_storage import ledger, orch, usage

setUpModule = isolate_concurrency


def burst(path, barrier, index):
    with ledger.ledger_settings(layout="split", rotate_bytes=1):
        for n in range(8):
            barrier.wait(RECOVERY_TIMEOUT)
            for i in range(3):
                orch._append_ledger(path, row(f"{index}-{n}-{i}"))


def interrupted_switch(path, mode, reserved):
    store = ledger.backend(path)
    with store.both_locks():
        ledger._rotate_locked(str(path), 1)
        if reserved:
            store._reserve(mode)
        os._exit(17)


class UsageRevision(unittest.TestCase):
    def seed(self, layout="split", legacy=False):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.path = Path(stack.enter_context(tempfile.TemporaryDirectory())) / "ledger"
        self.order = Path(str(self.path) + ".order")
        self.layout = layout
        self.mode = b"S" if layout == "split" else b"M"
        self.other = "single" if layout == "split" else "split"
        if not legacy and layout == "single":
            self.order.write_bytes(b"MM")
        stack.enter_context(ledger.ledger_settings(layout=layout, optimistic_attempts=3))
        self.store = ledger.backend(self.path)
        self.store.append_decision(row("seed", "old"))

    def append(self, key="k1"):
        orch._append_usage(self.path, [(usage(key), False)], 100, NOW)

    def flip(self, write=True):
        with ledger.ledger_settings(layout=self.other):
            if write:
                self.append()
            else:
                self.store._prepare(b"M" if self.mode == b"S" else b"S")
        self.store._prepare(self.mode)

    def rotate(self):
        with ledger.ledger_settings(layout=self.layout, rotate_bytes=1):
            for i in range(4):
                orch._append_ledger(self.path, row(str(i)))

    def race(self, change, expected=2, action=None, keys=("k1", "k2")):
        commit = self.store.commit
        calls = []

        def wrap(telemetry, prepare, **options):
            def counted():
                result = prepare()
                calls.append(result[1])
                if len(calls) == 1:
                    change()
                return result

            return commit(telemetry, counted, **options)

        with patch.object(self.store, "commit", wrap):
            if action:
                action()
            else:
                self.store.append_usage([(usage(k), False) for k in ("k1", "k2")], 100, NOW)
        records = [r for _, r in self.store.iter_entries(strict=True)]
        self.assertCountEqual([r["run_key"] for r in records if r.get("event") == "usage"], keys)
        self.assertEqual(len(calls), expected, calls)
        return records

    def test_split_round_trip(self):
        self.seed()
        self.race(self.flip)

    def test_single_round_trip(self):
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                self.seed("single", legacy)
                self.race(self.flip)

    def test_empty_switches_and_rotations(self):
        for layout in ("split", "single"):
            for empty in (False, True):
                with self.subTest(layout=layout, empty=empty):
                    self.seed(layout)
                    self.race(lambda empty=empty: self.flip(False) if empty else (self.flip(), self.rotate()))

    def test_decision_only(self):
        for layout in ("single", "split"):
            for change in (lambda: orch._append_ledger(self.path, row("more")), self.rotate,
                           lambda: ledger._rotate_ledger(str(self.path), 1)):
                with self.subTest(layout=layout, change=change):
                    self.seed(layout)
                    self.race(change, 1)

    def test_lazy_and_deduplicated_writes(self):
        self.seed()
        lazy = iter([(usage("k1"), False)])
        self.race(self.rotate, 1, lambda: self.store.append_usage(lazy, 100, NOW), ("k1",))
        self.race(self.rotate, 1, lambda: self.store.append_decision(
            usage("k2"), dedup_keys=("run_key",), dedup_events={"usage"}))

    def test_quota_sample(self):
        self.seed()
        sample = dict(provider="test", window="hour", used_percent=25)
        with patch.object(ledger, "backend", return_value=self.store):
            records = self.race(lambda: ledger._rotate_ledger(str(self.path), 1), 1,
                                lambda: ledger.append_quota_samples(orch, self.path, [sample], orch.get_now(NOW), 5), ())
        self.assertEqual(sum(r["event"] == "quota-sample" for r in records), 1)

    def extend(self, data):
        with self.path.open("ab") as stream:
            stream.write(data)

    def test_torn_decisions(self):
        for data in (b'{"event":"select","ref":"partial', b'garbage\nnull\n[]\n{"event":"select"}\n'):
            with self.subTest(data=data):
                self.seed()
                self.race(lambda data=data: self.extend(data), 1)

    def test_partial_at_start(self):
        for event in ("select", "usage"):
            with self.subTest(event=event):
                self.seed("single")
                self.extend(b'{"event":"')
                self.race(lambda event=event: self.extend(event.encode() + b'","run_key":"k1"}\n'),
                          2 if event == "usage" else 1)

    def test_fresh_mixed_segment(self):
        for suffix in (".archive-0000000000000001", ""):
            with self.subTest(suffix=suffix):
                self.seed()
                if not suffix:
                    ledger._rotate_ledger(str(self.path), 1)
                segment = Path(str(self.path) + suffix)
                self.race(lambda segment=segment: segment.write_text(json.dumps(usage("k1")) + "\n"))

    def crash(self, stage):
        child = multiprocessing.get_context("fork").Process(
            target=interrupted_switch, args=(self.path, b"M" if self.mode == b"S" else b"S", stage != "before"))
        child.start()
        child.join(RECOVERY_TIMEOUT)
        self.assertEqual(child.exitcode, 17)
        child.close()
        if stage == "recovered":
            self.store._prepare(self.mode)

    def test_interrupted_switch(self):
        for layout in ("single", "split"):
            for stage in ("before", "after", "recovered"):
                with self.subTest(layout=layout, stage=stage):
                    self.seed(layout)
                    self.race(lambda stage=stage: self.crash(stage), 1 if stage == "before" else 2)

    def test_repaired_order(self):
        self.seed()

        def repair():
            self.order.write_bytes(self.order.read_bytes() + b"\0")
            self.store._prepare(self.mode)

        self.race(repair, 1)
        self.assertEqual(set(self.order.read_bytes()), {ord("S")})

    def test_short_order(self):
        self.seed()
        self.race(lambda: self.order.write_bytes(b"S"))

    def test_hidden_switches(self):
        for layout in ("single", "split"):
            with self.subTest(layout=layout):
                self.seed(layout)
                self.race(lambda: (self.flip(), self.order.write_bytes(self.mode * 20)))

    def test_missing_order_requires_restore(self):
        self.seed("single", legacy=True)
        with self.assertRaisesRegex(OSError, "restore"):
            self.race(lambda: (self.flip(), self.order.unlink()))
        self.assertEqual([r["run_key"] for _, r in self.store.iter_entries() if r.get("event") == "usage"], ["k1"])

    def test_migration_and_recycled_path_identity(self):
        reports = orch._sibling_module("orch_ledger_reports")
        for rotate in (False, True):
            with self.subTest(rotate=rotate), ExitStack() as stack:
                self.seed("single")
                original = self.path.stat()

                def migrate(rotate=rotate, original=original, stack=stack):
                    self.assertEqual(reports._migrate_ledger(orch, self.path, {"old": "new"}), 1)
                    if rotate:
                        ledger._rotate_ledger(str(self.path), 1)
                        self.append()
                        orch._append_ledger(self.path, row("padding" * 100))
                        real_stat = os.stat

                        def reused(path, *args, **kwargs):
                            current = real_stat(path, *args, **kwargs)
                            if path == str(self.path):
                                fields = list(current)
                                fields[1:3] = original.st_ino, original.st_dev
                                return os.stat_result(fields)
                            return current

                        module = orch._sibling_module("orch_store")
                        stack.enter_context(patch.object(module, "os", SimpleNamespace(**{**vars(os), "stat": reused})))

                self.race(migrate)

    def test_concurrent_decision_rotations(self):
        self.seed()
        barrier = multiprocessing.get_context("fork").Barrier(3)
        with processes(burst, [(self.path, barrier, i) for i in range(2)]) as workers:
            for n in range(8):
                self.race(lambda: barrier.wait(RECOVERY_TIMEOUT), 1,
                          lambda n=n: self.store.append_usage([(usage(str(n)), False)], 100, NOW),
                          tuple(map(str, range(n + 1))))
            for _, channel in workers:
                receive(channel, monotonic() + RECOVERY_TIMEOUT)

    def test_keyed_usage_checks_other_stream(self):
        self.seed()
        keyed = {**usage("k1"), "idempotency_key": "shared"}
        records = self.race(lambda: self.store.append_decision({**row("other"), "idempotency_key": "shared"}),
                            2, lambda: self.store.append_usage([(keyed, False)], 100, NOW), ())
        self.assertEqual(sum(r.get("idempotency_key") == "shared" for r in records), 1)

    def test_validation_read_budget(self):
        self.seed()
        self.extend(b'{"event":"select"}\n' * 20000)
        ledger._rotate_ledger(str(self.path), 1)
        self.extend(b'{"event":"select"}\n' * 20000)
        module = orch._sibling_module("orch_store")
        accepts = module._UsageRevision.accepts
        reads = []
        measuring = False
        real_open = open

        def tracked(*args, **kwargs):
            stream = real_open(*args, **kwargs)
            for method in ("read", "readline"):
                def count(*args, original=getattr(stream, method), **kwargs):
                    data = original(*args, **kwargs)
                    if measuring:
                        reads.append(len(data))
                    return data
                setattr(stream, method, count)
            return stream

        def validate(snapshot, invalidates, keyed):
            nonlocal measuring
            measuring = True
            try:
                return accepts(snapshot, invalidates, keyed)
            finally:
                measuring = False

        delta = b'{"event":"select"}\n'
        with patch("builtins.open", tracked), patch.object(module._UsageRevision, "accepts", validate):
            self.race(lambda: (self.store._reserve(b"S"), self.extend(delta)), 1)
        self.assertEqual(sum(reads), 1 + len(delta))

    def test_empty_switch_during_keyed_usage(self):
        self.seed()
        ledger._rotate_ledger(str(self.path), 1)
        keyed = {**usage("k1"), "idempotency_key": "once"}
        self.race(lambda: self.flip(False), 2, lambda: self.store.append_usage([(keyed, False)], 100, NOW), ("k1",))
