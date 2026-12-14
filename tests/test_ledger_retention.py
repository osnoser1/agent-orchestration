"""Lossless split retention, including interrupted publication and overlapping readers."""

import json
import multiprocessing
import os
from pathlib import Path
import random
import shlex
import shutil
import threading
import tempfile
from time import monotonic
import unittest
from unittest.mock import patch

from tests._concurrency_fixture import Fixture, NOW, isolate_concurrency, processes, receive, row
from tests._orch_test_support import orch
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
        with self.assertRaisesRegex(RuntimeError, "(?s)old-layout.*orch.py ledger-check --repair"):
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

    @unittest.skipUnless(hasattr(os, "fork"), "POSIX process race")
    def test_retention_race_preserves_unpublished_data(self):
        self.seed(4)
        before = read(self.path)
        path = self.store.path
        ctx = multiprocessing.get_context("fork")
        renamed, ready = ctx.Event(), ctx.Event()
        replace = os.replace

        def compete():
            self.assertTrue(renamed.wait(10))
            with ledger._file_lock(path + ".retention.lock", blocking=False) as free:
                if not free:
                    ready.set()
            ledger._retain(path, 0)
            ready.set()

        def pause(src, dst):
            replace(src, dst)
            if src == path + ".rollup.tmp":
                renamed.set()
                self.assertTrue(ready.wait(10))
                self.assertTrue(Path(dst).exists(), "second retainer deleted unpublished rollup")

        with processes(compete, [()]) as children, patch.object(os, "replace", pause):
            ledger._retain(path, 10**20)
            receive(children[0][1], monotonic() + 10)
        self.assertEqual(read(self.path), before)

    def test_publish_cannot_revert_alias_migration(self):
        self.seed(4)
        path = self.store.usage
        reports = orch._sibling_module("orch_ledger_reports")
        replace = os.replace
        migrations = []

        def race(src, dst):
            if src == path + ".rollup.tmp":
                with ledger._file_lock(path + ".lock", blocking=False) as free:
                    blocked = not free
                if not blocked:
                    migrations.append(reports._migrate_ledger(orch, self.path, {"old": "new"}))
            replace(src, dst)

        with patch.object(os, "replace", race):
            try:
                ledger._retain(path, 10**20)
            finally:
                if migrations:
                    self.assertEqual(read(self.path).count(b'"repo":"new"'), migrations[0])
        self.assertEqual(reports._migrate_ledger(orch, self.path, {"old": "new"}), 4)
        self.assertEqual(read(self.path).count(b'"repo":"new"'), 4)

    def test_migration_waits_for_pending_cleanup(self):
        self.interrupt_publish()
        reports = orch._sibling_module("orch_ledger_reports")
        with self.assertRaises(reports._MigrationConflict):
            reports._migrate_ledger(orch, self.path, {"old": "new"})
        self.assertEqual(read(self.path).count(b'"repo":"old"'), 4)

    def test_missing_published_data_preserves_sources(self):
        self.interrupt_publish()
        path = self.store.usage
        sources = {p: Path(p).read_bytes() for p in ledger._numbered_archives(path)}
        Path(ledger._ledger_archives(path)[0]).unlink()
        with self.assertRaises(OSError):
            ledger._retain(path, 10**20)
        self.assertEqual({p: Path(p).read_bytes() for p in ledger._numbered_archives(path)}, sources)

    def test_reused_archive_survives_interrupted_compaction(self):
        self.seed(4)
        path = self.store.path
        stage = ledger._stage_index

        def interrupt(stream, index):
            if not index["sources"]:
                raise InterruptedError
            stage(stream, index)

        with patch.object(ledger, "_stage_index", interrupt), self.assertRaises(InterruptedError):
            ledger._retain(path, 10**20)
        self.assertEqual(ledger._numbered_archives(path), [])
        reused = Path(f"{path}.archive-{1:016d}")
        expected = read(self.path)
        original = Path(path).read_bytes()
        os.replace(path, reused)
        with self.assertRaisesRegex(ValueError, "changed pending source"):
            ledger._retain(path, None)
        self.assertEqual(reused.read_bytes(), original)
        self.follow_repair()
        self.assertEqual(read(self.path), expected)

    def test_replaced_rollup_preserves_sources(self):
        self.interrupt_publish()
        data = Path(ledger._ledger_archives(self.store.usage)[0])
        replacement = data.with_suffix(".replacement")
        replacement.write_bytes(b"x" * data.stat().st_size)
        os.replace(replacement, data)
        self.assert_cleanup_holds()

    def test_truncated_rollup_preserves_sources(self):
        self.interrupt_publish()
        data = Path(ledger._ledger_archives(self.store.usage)[0])
        os.truncate(data, data.stat().st_size // 2)
        self.assert_cleanup_holds()

    def assert_cleanup_holds(self):
        path = self.store.usage
        sources = {p: Path(p).read_bytes() for p in ledger._numbered_archives(path)}
        self.assertEqual(len(sources), 3)
        with self.assertRaisesRegex(OSError, "restore the published rollup"):
            ledger._retain(path, None)
        self.assertEqual({p: Path(p).read_bytes() for p in ledger._numbered_archives(path)}, sources)

    def follow_repair(self):
        with self.assertRaises(RuntimeError) as error:
            self.fixture.cli("ledger-check")
        message = str(error.exception)
        self.assertNotIn("Only for new rows", message)
        self.assertNotIn("mv -n", message)
        command = shlex.split(message.split("then rerun ")[-1])
        self.assertEqual(command[:3], ["orch.py", "ledger-check", "--repair"])
        self.fixture.cli(*command[1:])
        self.fixture.cli("ledger-check")

    def test_mixed_stream_repair_lists_every_rename_in_order(self):
        self.seed(7)
        expected = read(self.path)
        for stream, through in ((self.store.path, 3), (self.store.usage, 4)):
            for name in ledger._numbered_archives(stream)[through:]:
                os.utime(name, (3, 3))
            ledger._retain(stream, 2_000_000_000)
            for i in range(1, 7 - through):
                os.rename(f"{stream}.archive-{through + i:016d}", f"{stream}.archive-{i:016d}")
        self.follow_repair()
        self.assertEqual(read(self.path), expected)

    def test_downgraded_rotations(self):
        self.check_rotations(["split"] * 3)

    def test_downgraded_single(self):
        self.check_rotations(["single"] * 3)

    def test_downgraded_layout_switch(self):
        self.check_rotations(["split"] * 3 + ["single"] * 3)

    def test_interleaved_versions(self):
        self.check_rotations(["split", "current", "split"])

    def test_rotation_between_check_and_repair(self):
        self.seed(4)
        expected = read(self.path)
        for stream in (self.store.path, self.store.usage):
            ledger._retain(stream, 10**20)
        with (patch.object(ledger, "_ledger_archives", ledger._numbered_archives),
              patch.object(ledger, "_numbered_rollups", lambda _: []),
              ledger.ledger_settings(layout="split", rotate_bytes=1, usage_rotate_bytes=1)):
            for i in range(3):
                ledger._append_ledger(self.path, row(f"old{i}"))
                ledger._append_ledger(self.path, usage(f"usage{i}"))
        command = shlex.split(self.repair_error().split("then rerun ")[-1])
        self.assertIn("--repair", command)
        self.assertTrue(ledger._rotate_ledger(self.store.path, 1))
        self.assertTrue(ledger._rotate_ledger(self.store.usage, 1))
        self.fixture.cli(*command[1:])
        self.assertTrue(read(self.path).startswith(expected))
        entries = list(self.store.iter_entries(strict=True))
        self.assertEqual([r.get("ref") or r.get("run_key") for _, r in entries[8:]],
                         ["old0", "usage0", "old1", "usage1", "old2", "usage2"])

    def test_repair_blocks_writer_between_moves(self):
        self.seed(7)
        path = self.store.path
        before = read(self.path)
        for name in ledger._numbered_archives(path)[3:]:
            os.utime(name, (3, 3))
        ledger._retain(path, 2_000_000_000)
        for n in (1, 2, 3):
            os.rename(f"{path}.archive-{n + 3:016d}", f"{path}.archive-{n:016d}")
        started = threading.Event()
        done = threading.Event()

        def rotate():
            started.set()
            if ledger._rotate_ledger(path, 1):
                done.set()

        writer = threading.Thread(target=rotate)
        rename = os.rename

        def race(src, dst):
            rename(src, dst)
            if not started.is_set():
                writer.start()
                self.assertTrue(started.wait(5))
                self.assertFalse(done.wait(0.05))

        with patch.object(os, "rename", race):
            ledger._repair().repair(ledger, self.store)
        writer.join(5)
        self.assertTrue(done.is_set())
        self.assertEqual(read(self.path), before)

    def test_repair_restarts_after_every_move(self):
        self.check_rotations(["split"] * 3 + ["single"] * 3, restart=True)

    def test_old_writer_during_repair(self):
        self.check_rotations(["split"] * 3, restart=True, write=True)

    def test_same_directory_backups(self):
        self.check_rotations(["single"] * 3, backup=True)

    def test_disabled_retention_ignores_strays(self):
        self.seed(4)
        for suffix in ("bad", "1.", "0000000000000003.bak"):
            Path(f"{self.store.path}.archive-{suffix}").touch()
        self.fixture.cli("ledger-check")

    def test_pending_copy_after_unterminated_segment(self):
        self.seed(4)
        path = self.store.path
        first, second, third = map(Path, ledger._numbered_archives(path))
        first.write_bytes(first.read_bytes().rstrip(b"\n"))
        expected = read(self.path)
        with patch.object(ledger, "_finish_rollup", side_effect=[None, InterruptedError]), self.assertRaises(InterruptedError):
            ledger._retain(path, 10**20)
        first.unlink()
        for name in (second, third):
            copy = name.with_suffix(".copy")
            shutil.copy2(name, copy)
            os.replace(copy, name)
        self.assertIn("verified copy", self.fixture.cli("ledger-check"))
        self.assertEqual(expected, read(self.path))
        self.assertFalse(ledger._numbered_archives(path))

    def test_gap_between_conflicts_stays_visible(self):
        self.seed(4)
        path = self.store.path
        ledger._retain(path, 10**20)
        for number in (1, 3):
            Path(f"{path}.archive-{number:016d}").touch()
        message = self.repair_error()
        self.assertIn("Restore missing numbered segments", message)
        missing = f"{path}.archive-{2:016d}"
        self.assertIn(f": >> {missing}", message)
        with self.assertRaises(RuntimeError) as error:
            self.fixture.cli("ledger-check", "--repair")
        self.assertIn(f": >> {missing}", str(error.exception).splitlines())
        Path(missing).touch()
        self.fixture.cli("ledger-check", "--repair")
        self.fixture.cli("ledger-check")
        self.assertNotIn("mv -n", message)

    def test_repair_number_limit(self):
        self.seed(4)
        path = self.store.path
        ledger._retain(path, 10**20)
        through = 10**16 - 2
        os.rename(ledger._ledger_archives(path)[0], f"{path}.rollup-{through:016d}")
        Path(path + ".rollup").write_text(json.dumps({"version": 1, "through": str(through), "sources": {}}))
        first = f"{path}.archive-{1:016d}"
        Path(first).touch()
        self.assertIn("--repair", self.repair_error())
        Path(f"{path}.archive-{2:016d}").touch()
        message = self.repair_error()
        self.assertIn("16-digit archive numbers", message)
        self.assertNotIn("mv -n", message)
        Path(f"{path}.archive-{2:016d}").unlink()
        self.fixture.cli("ledger-check", "--repair")
        self.assertTrue(Path(f"{path}.archive-{through + 1}").exists())

    def repair_error(self):
        with self.assertRaises(RuntimeError) as error:
            self.fixture.cli("ledger-check")
        return str(error.exception)

    def check_rotations(self, layouts, restart=False, write=False, backup=False):
        self.seed(4)
        for stream in (self.store.path, self.store.usage):
            ledger._retain(stream, 10**20)
        expected = list(self.store.iter_entries(strict=True))

        def append(i, layout):
            old = layout != "current"
            with (patch.object(ledger, "_ledger_archives", ledger._numbered_archives if old else ledger._ledger_archives),
                  patch.object(ledger, "_numbered_rollups", (lambda _: []) if old else ledger._numbered_rollups),
                  ledger.ledger_settings(layout=layout if old else "split", rotate_bytes=1, usage_rotate_bytes=1)):
                for event in (row(f"new{i}"), usage(f"usage{i}")):
                    ledger._append_ledger(self.path, event)

        for i, layout in enumerate(layouts):
            append(i, layout)
        if backup:
            for name in list(self.path.parent.glob("ledger.jsonl*")):
                for suffix in (".bak", ".orig", "~"):
                    shutil.copy2(name, str(name) + suffix)
        if restart:
            self.assertIn("--repair", self.repair_error())
            if write:
                append(len(layouts), "current")
                layouts.append("current")
            rename = os.rename
            moved = []

            def interrupt(src, dst):
                for stream in (self.store.path, self.store.usage):
                    with ledger._file_lock(stream + ".retention.lock", blocking=False) as acquired:
                        self.assertFalse(acquired)
                    with ledger._file_lock(stream + ".lock", blocking=False) as acquired:
                        self.assertFalse(acquired)
                rename(src, dst)
                moved.append(dst)
                raise InterruptedError

            for _ in range(30):
                with patch.object(os, "rename", interrupt):
                    try:
                        ledger._repair().repair(ledger, self.store)
                    except InterruptedError:
                        if write:
                            append(len(layouts), "split")
                            layouts.append("split")
                    else:
                        break
            else:
                self.fail("repair did not converge")
            self.assertGreater(len(moved), 1)
            self.fixture.cli("ledger-check")
        else:
            self.follow_repair()
        actual = list(self.store.iter_entries(strict=True))
        self.assertEqual(actual[:len(expected)], expected)
        self.assertEqual([r.get("ref") or r.get("run_key") for _, r in actual[len(expected):]],
                         [key for i in range(len(layouts)) for key in (f"new{i}", f"usage{i}")])

    def test_punctuation_in_segment_names(self):
        self.seed(4)
        expected = read(self.path)
        ledger._retain(self.store.usage, 10**20)
        self.fixture.assets.write_text("preferences: {ledger: {layout: split, retention_enabled: true}}\n")
        for name, mark in zip(ledger._numbered_archives(self.store.path)[1:], (" ", ";")):
            os.rename(name, name + mark)
        for stream, kind, mark in ((self.store.path, "archive", "."), (self.store.usage, "rollup", ",")):
            name = ledger._ledger_archives(stream)[0]
            self.assertIn(f".{kind}-", name)
            os.rename(name, name + mark)
        self.follow_repair()
        self.assertEqual(read(self.path), expected)

    def test_unrecoverable_suffixes_require_backup_inventory(self):
        self.seed(4)
        self.fixture.assets.write_text("preferences: {ledger: {layout: split, retention_enabled: true}}\n")
        names = [f"{self.store.path}.archive-{suffix}" for suffix in ("bad", "1.", "7.", "7,")]
        for name in names:
            Path(name).touch()
        with self.assertRaises(RuntimeError) as error:
            self.fixture.cli("ledger-check")
        message = str(error.exception)
        self.assertIn("backup inventory", message)
        self.assertNotIn("mv -n", message)
        for name in names:
            self.assertIn(name, message)

    def test_superset_keeps_unpublished_tail(self):
        self.interrupt_publish()
        path = Path(ledger._numbered_archives(self.store.usage)[0])
        original = path.read_bytes()
        extra = Path(self.store.usage).read_bytes().replace(b'"run_key":"3"', b'"run_key":"extra"')
        path.write_bytes(original + extra)
        for flags in ((), ("--repair",)):
            with self.assertRaisesRegex(RuntimeError, f"first {len(original)} bytes"):
                self.fixture.cli("ledger-check", *flags)
            self.assertEqual(path.read_bytes(), original + extra)
        path.write_bytes(extra)
        self.fixture.cli("ledger-check", "--repair")
        self.assertEqual(Path(f"{self.store.usage}.archive-{4:016d}").read_bytes(), extra)

    def test_partial_published_copy_is_not_replayed(self):
        self.seed(4)
        stream = self.store.path
        first, middle, last = map(Path, ledger._numbered_archives(stream))
        rows = [first.read_bytes(), middle.read_bytes(), last.read_bytes()]
        first.write_bytes(b"".join(rows))
        middle.unlink()
        last.unlink()
        expected = read(self.path)
        with patch.object(ledger, "_finish_rollup", side_effect=[None, InterruptedError]), self.assertRaises(InterruptedError):
            ledger._retain(stream, 10**20)
        for partial in (rows[0], b"".join(rows[:2]), b"".join(rows[1:])):
            first.write_bytes(partial)
            with self.assertRaisesRegex(RuntimeError, "already published"):
                self.fixture.cli("ledger-check")
            self.assertEqual(first.read_bytes(), partial)
        self.fixture.cli("ledger-check", "--repair")
        self.assertEqual(read(self.path), expected)

    def test_backup_suffixes_are_ignored_with_retention_enabled(self):
        self.seed(4)
        self.fixture.assets.write_text("preferences: {ledger: {layout: split, retention_enabled: true}}\n")
        for suffix in (".bak", ".orig", "~"):
            for kind in ("archive", "rollup"):
                Path(f"{self.store.path}.{kind}-0000000000000001{suffix}").touch()
        self.assertNotIn("Invalid segment name", self.fixture.cli("ledger-check"))

    def test_pending_copy_changes_during_verification(self):
        self.interrupt_publish()
        stream = self.store.usage
        first = Path(ledger._numbered_archives(stream)[0])
        os.utime(first, (2, 2))
        verify = ledger._repair().matches_span

        def race(*args):
            result = verify(*args)
            self.assertTrue(result)
            with first.open("ab") as target:
                target.write(b"new row\n")
            return result

        with patch.object(ledger._repair(), "matches_span", race), self.assertRaisesRegex(OSError, "changed during"):
            ledger._retain(stream, None)
        self.assertTrue(first.read_bytes().endswith(b"new row\n"))

    def test_pending_metadata_changes(self):
        self.interrupt_publish()
        expected = read(self.path)
        first, middle, last = ledger._numbered_archives(self.store.usage)
        os.link(first, self.path.parent / "backup")
        os.chmod(middle, 0o640)
        os.utime(last, ns=(123, os.stat(last).st_mtime_ns))
        self.fixture.cli("ledger-check")
        self.assertEqual(read(self.path), expected)
        self.assertFalse(ledger._numbered_archives(self.store.usage))

    def test_pending_conflicts_exclude_unchanged_sources(self):
        self.interrupt_publish()
        stream = self.store.usage
        first, unchanged, last = ledger._numbered_archives(stream)
        for name in (first, last):
            Path(name).write_bytes(Path(stream).read_bytes())
        with self.assertRaises(RuntimeError) as error:
            self.fixture.cli("ledger-check")
        message = str(error.exception)
        self.assertNotIn(unchanged, message)
        self.assertIn("changed pending source", message)
        self.assertIn("--repair", message)
        for name in (first, last):
            self.assertIn(name, message)
        self.assertEqual(ledger._numbered_archives(stream), [first, unchanged, last])

    def test_gap_prevents_consolidation(self):
        self.seed(4)
        path = self.store.path
        first, middle, last = ledger._numbered_archives(path)
        Path(middle).unlink()
        with self.assertRaisesRegex(ValueError, "missing numbered"):
            ledger._retain(path, 10**20)
        self.assertEqual(ledger._ledger_archives(path), [first, last])

    def test_rotation_respects_rollup_and_mixed_versions_hold(self):
        self.seed(4)
        path = self.store.path
        ledger._retain(path, 10**20)
        self.assertTrue(ledger._rotate_ledger(path, 1))
        self.assertEqual(ledger._numbered_archives(path), [f"{path}.archive-{4:016d}"])
        reused = Path(f"{path}.archive-{1:016d}")
        os.replace(f"{path}.archive-{4:016d}", reused)
        original = reused.read_bytes()
        for enabled in ("false", "true"):
            self.fixture.assets.write_text("preferences: {ledger: {layout: split, retention_enabled: " + enabled + "}}\n")
            with self.assertRaises(RuntimeError) as error:
                self.fixture.cli("ledger-check", "--migrate", "--repo", "demo", "--repo-dir", self.fixture.root,
                                 "--plans-dir", self.fixture.plans, "--ledger", path)
            message = str(error.exception)
            self.assertIn(f"orch.py history --ledger {reused}", message)
            self.assertNotIn("move ", message)
            retry = shlex.split(message.split("then rerun ")[-1])
            self.assertIn("--migrate", retry)
            for flag, value in (("--repo", "demo"), ("--repo-dir", self.fixture.root), ("--plans-dir", self.fixture.plans),
                                ("--ledger", path), ("--assets", self.fixture.assets), ("--now", NOW)):
                self.assertEqual(retry[retry.index(flag) + 1], str(value))
            self.assertEqual(reused.read_bytes(), original)

    def test_unindexed_rollup_is_preserved(self):
        self.seed(4)
        path = self.store.path
        ledger._retain(path, 10**20)
        data = Path(ledger._ledger_archives(path)[0])
        original = data.read_bytes()
        Path(path + ".rollup").unlink()
        with self.assertRaises(RuntimeError) as error:
            self.fixture.cli("ledger-check")
        self.assertIn(f"orch.py history --ledger {data}", str(error.exception))
        self.assertEqual(data.read_bytes(), original)
        self.assertTrue(ledger._rotate_ledger(path, 1))
        self.assertEqual(ledger._numbered_archives(path), [f"{path}.archive-{4:016d}"])

    def test_disabled_retention_finishes_only_pending_migration_cleanup(self):
        self.interrupt_publish()
        self.fixture.assets.write_text("preferences: {ledger: {repo_aliases: {old: new}}}\n")
        self.assertIn("migrated: 4 row(s)", self.fixture.cli("ledger-check", "--migrate"))
        self.assertEqual(read(self.path).count(b'"repo":"new"'), 4)
        self.assertEqual(len(ledger._numbered_archives(self.store.path)), 3)
        self.assertFalse(ledger._rollup(self.store.usage)["sources"])

    def interrupt_publish(self):
        self.seed(4)
        stream = self.store.usage
        finish = ledger._finish_rollup

        def stop(path, folder):
            if ledger._rollup(path):
                raise InterruptedError
            finish(path, folder)

        with patch.object(ledger, "_finish_rollup", stop), self.assertRaises(InterruptedError):
            ledger._retain(stream, 10**20)

    def test_migration_after_interrupted_publication(self):
        self.interrupt_publish()
        self.fixture.assets.write_text("preferences: {ledger: {layout: split, retention_enabled: true, repo_aliases: {old: new}}}\n")
        self.assertIn("migrated: 4 row(s)", self.fixture.cli("ledger-check", "--migrate"))
        self.assertEqual(read(self.path).count(b'"repo":"new"'), 4)
        self.assertFalse(list(self.path.parent.glob("*.archive-*")))

    def test_mutated_source_aborts_publication(self):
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
