"""Lossless split retention, including interrupted publication and overlapping readers."""

import os
from pathlib import Path
import random
import tempfile
import unittest

from tests._concurrency_fixture import Fixture, isolate_concurrency, row
from tests.test_ledger_storage import ledger, read, usage

setUpModule = isolate_concurrency


class TestRetention(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.fixture = Fixture(Path(tmp.name) / "fixture")
        self.path = self.fixture.ledger
        self.store = ledger.backend(self.path)

    def seed(self, count=12):
        with ledger.ledger_settings(layout="split", rotate_bytes=1, usage_rotate_bytes=1):
            for i in range(count):
                ledger._append_ledger(self.path, row(str(i)))
                ledger._append_ledger(self.path, usage(str(i)))
        for archive in self.path.parent.glob("*.archive-*"):
            os.utime(archive, (1, 1))

    def test_opt_in_window_and_rollback(self):
        self.seed()
        before = read(self.path)
        for settings in ("layout: split", "retention_enabled: true", "layout: split, retention_enabled: true, retention_days: 30000"):
            self.fixture.assets.write_text("preferences: {ledger: {" + settings + "}}\n")
            self.fixture.cli("ledger-check")
            self.assertEqual(len(list(self.path.parent.glob("*.archive-*"))), 22)
        self.fixture.assets.write_text("preferences: {ledger: {layout: split, retention_enabled: true}}\n")
        self.fixture.cli("ledger-check")
        self.assertEqual(list(self.path.parent.glob("*.archive-*")), [])
        self.assertEqual(before, read(self.path))
        ledger._append_ledger(self.path, row("rollback"))
        self.assertTrue(read(self.path).startswith(before))

    def test_randomized_history_and_decisions_across_generations(self):
        rng = random.Random(652)
        control = self.path.parent / "control"
        with ledger.ledger_settings(layout="split", rotate_bytes=450, usage_rotate_bytes=650):
            for cycle in range(5):
                for i in range(45):
                    key = str(rng.randrange(100))
                    event = rng.choice([row(key), usage(key), dict(event="quota-sample", n=i),
                                        dict(event="review-round", ref=key, run_id=str(i), result="clean")])
                    event.update(host_id="writer", idempotency_key=f"{cycle}-{i}")
                    for path in (control, self.path):
                        ledger._append_ledger(path, event)
                for stream in (self.store.path, self.store.usage):
                    archives = ledger._ledger_archives(stream)
                    for name in archives[:-1]:
                        os.utime(name, (1, 1))
                    ledger._retain(stream, 2_000_000_000)
                self.assertEqual(read(control), read(self.path))
                self.assertEqual(list(ledger.backend(control).iter_decisions()), list(self.store.iter_decisions()))
                self.assertTrue(self.store.has_idempotency_key("0-1"))
                for key in ("2", str(100 + cycle)):
                    results = [ledger._append_usage(p, [(usage(key), False)], 1000, "now")
                               for p in (control, self.path)]
                    self.assertEqual(*results)
                self.assertEqual(read(control), read(self.path))

    def test_reader_resumes_after_publication_and_torn_boundary(self):
        self.seed()
        archives = ledger._ledger_archives(self.store.path)
        Path(archives[1]).write_bytes(b'{"event":"torn"')
        Path(archives[3]).write_bytes(b'{"event":"complete"}')
        before = list(self.store.iter_entries(strict=True))
        reader = self.store.iter_entries(strict=True)
        first = next(reader)
        for stream in (self.store.path, self.store.usage):
            ledger._retain(stream, 10**20)
        self.assertEqual([first, *reader], before)
        self.assertEqual(list(self.store.iter_entries(strict=True)), before)
        with self.assertRaisesRegex(ValueError, "malformed"):
            list(self.store.iter_entries(strict=True, validate=True))

    def test_append_and_rotate_during_copy(self):
        from concurrent.futures import ThreadPoolExecutor
        from unittest.mock import patch
        self.seed()
        before = read(self.path)
        copy = ledger._copy_segment
        writes = []

        def append():
            with ledger.ledger_settings(layout="split", rotate_bytes=1, usage_rotate_bytes=1):
                ledger._append_ledger(self.path, row("new"))
                ledger._append_ledger(self.path, usage("new"))

        def race(*args):
            copy(*args)
            if not writes:
                writes.append(pool.submit(append))
                writes[0].result(timeout=5)

        with ThreadPoolExecutor(1) as pool, patch.object(ledger, "_copy_segment", race):
            ledger._retain(self.store.path, 2_000_000_000)
        self.assertTrue(read(self.path).startswith(before))
        self.assertEqual(read(self.path).count(b'"new"'), 2)

    def test_overlapping_import_is_preserved_and_rejected(self):
        self.seed()
        archive = Path(ledger._ledger_archives(self.store.path)[0])
        ledger._retain(self.store.path, 2_000_000_000)
        archive.write_bytes(b'{"event":"legacy"}\n')
        self.fixture.assets.write_text("preferences: {ledger: {layout: split, retention_enabled: true}}\n")
        with self.assertRaisesRegex(RuntimeError, "old-layout.*orch.py ledger-check --ledger"):
            self.fixture.cli("ledger-check")
        self.assertEqual(archive.read_bytes(), b'{"event":"legacy"}\n')

    @unittest.skipUnless(hasattr(os, "fork"), "POSIX crash injection")
    def test_kill_after_every_filesystem_step(self):
        import sys
        self.seed(3)
        before = read(self.path)
        base = self.store.path
        originals = {name: Path(name).read_bytes() for name in ledger._ledger_archives(base)}
        for step in range(1, 300):
            for name in self.path.parent.glob(self.path.name + ".rollup*"):
                name.unlink()
            for name, data in originals.items():
                Path(name).write_bytes(data)
            pid = os.fork()
            if pid == 0:
                remaining = step

                def crash(frame, what, func):
                    nonlocal remaining
                    if what == "c_return" and func.__name__ in {
                        "open", "read", "write", "flush", "fsync", "close", "replace", "unlink",
                        "lstat", "stat", "scandir", "__exit__",
                    }:
                        remaining -= 1
                        if not remaining:
                            os._exit(42)

                try:
                    sys.setprofile(crash)
                    ledger._retain(base, 10**20)
                    os._exit(0)
                except BaseException:
                    os._exit(1)
            status = os.waitpid(pid, 0)[1]
            code = os.waitstatus_to_exitcode(status)
            self.assertIn(code, (0, 42), step)
            self.assertEqual(read(self.path), before, step)
            ledger._retain(base, 10**20)
            self.assertEqual(read(self.path), before, step)
            self.assertEqual(len(ledger._ledger_archives(base)), 1)
            self.assertFalse(list(self.path.parent.glob("*.pending")))
            self.assertFalse(list(self.path.parent.glob("*.tmp")))
            if code == 0:
                self.assertGreater(step, 25)
                return
        self.fail("crash sweep did not reach completion")

    def test_rollup_calibration_uses_bounded_buffers(self):
        from time import perf_counter
        import tracemalloc
        block = b'{"event":"usage","run_key":"example"}\n' * 4096
        for scale in (1, 10):
            path = str(self.path) + str(scale)
            for i in range(1, 5):
                Path(f"{path}.archive-{i:016d}").write_bytes(block * scale)
            tracemalloc.start()
            try:
                start = perf_counter()
                ledger._retain(path, 10**20)
                elapsed = perf_counter() - start
                peak = tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()
            self.assertEqual(Path(ledger._ledger_archives(path)[0]).stat().st_size, len(block) * scale * 4)
            self.assertLess(peak, 1024 * 1024, (scale, elapsed, peak))

    def test_migration_after_interrupted_publication(self):
        from unittest.mock import patch
        self.seed(4)
        stream = self.store.usage
        finish = ledger._finish_rollup

        def stop(path, folder):
            if ledger._rollup(path):
                raise InterruptedError
            finish(path, folder)

        with patch.object(ledger, "_finish_rollup", stop), self.assertRaises(InterruptedError):
            ledger._retain(stream, 10**20)
        self.fixture.assets.write_text("preferences: {ledger: {layout: split, retention_enabled: true, repo_aliases: {old: new}}}\n")
        self.assertIn("migrated: 4 row(s)", self.fixture.cli("ledger-check", "--migrate"))
        self.assertEqual(read(self.path).count(b'"repo":"new"'), 4)
        self.assertFalse(list(self.path.parent.glob("*.archive-*")))

    def test_mutated_source_aborts_publication(self):
        from unittest.mock import patch
        self.seed(3)
        copy = ledger._copy_segment

        def change(name, out):
            copy(name, out)
            with open(name, "ab") as source:
                source.write(b'{"event":"extra"}\n')

        with patch.object(ledger, "_copy_segment", change), self.assertRaises(OSError):
            ledger._retain(self.store.path, 10**20)
        self.assertIsNone(ledger._rollup(self.store.path))
        ledger._retain(self.store.path, 10**20)
        self.assertEqual(read(self.path).count(b'"extra"'), 2)

    def test_window_boundary_stops_at_first_fresh_archive(self):
        from tests._concurrency_fixture import NOW
        from datetime import datetime
        self.seed(5)
        before = read(self.path)
        files = ledger._ledger_archives(self.store.path)
        cutoff = int(datetime.fromisoformat(NOW.replace("Z", "+00:00")).timestamp()) - 90 * 86400
        for name, stamp in zip(files, (cutoff - 1, cutoff, cutoff + 1, cutoff - 1)):
            os.utime(name, (stamp, stamp))
        self.fixture.assets.write_text("preferences: {ledger: {layout: split, retention_enabled: true}}\n")
        self.fixture.cli("ledger-check")
        self.assertEqual(ledger._ledger_archives(self.store.path)[1:], files[2:])
        self.assertEqual(read(self.path), before)

    def test_directory_sync_failure_keeps_all_sources(self):
        from unittest.mock import patch
        self.seed(4)
        before = read(self.path)
        original = ledger._ledger_archives(self.store.path)
        with patch.object(ledger, "_sync_directory", side_effect=OSError):
            with self.assertRaises(OSError):
                ledger._retain(self.store.path, 10**20)
        self.assertEqual(ledger._ledger_archives(self.store.path), original)
        ledger._retain(self.store.path, 10**20)
        self.assertEqual(read(self.path), before)

    def test_missing_order_prevents_retirement(self):
        self.seed(4)
        Path(self.store.order).unlink()
        self.fixture.assets.write_text("preferences: {ledger: {layout: split, retention_enabled: true}}\n")
        with self.assertRaisesRegex(RuntimeError, "restore the ledger .order.*orch.py ledger-check"):
            self.fixture.cli("ledger-check")
        self.assertEqual(len(list(self.path.parent.glob("*.archive-*"))), 6)
