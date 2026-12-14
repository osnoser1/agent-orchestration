"""Safety checks on repairs of rolled-up ledger streams."""

from pathlib import Path
import json
import os
import shutil
import tracemalloc
import unittest
from unittest.mock import patch

from tests import test_ledger_retention as retention
from tests._concurrency_fixture import isolate_concurrency
from tests.test_ledger_storage import ledger, read

setUpModule = isolate_concurrency


class TestRepair(unittest.TestCase):
    setUp = retention.TestRetention.setUp
    seed = retention.TestRetention.seed

    def numbered(self, n):
        return Path(f"{self.path}.archive-{n:016d}")

    def rolled(self):
        self.seed(7)
        for n in (4, 5, 6):
            os.utime(self.numbered(n), (3, 3))
        ledger._retain(self.store.path, 2_000_000_000)
        self.fixture.assets.write_text("preferences: {ledger: {layout: split, retention_enabled: true}}\n")

    def check_gap(self, missing):
        for flags in ((), ("--repair",)):
            with self.assertRaises(RuntimeError) as error:
                self.fixture.cli("ledger-check", *flags)
            message = str(error.exception)
            self.assertIn(f": >> {missing}", message.splitlines())
            self.assertIn("from the same backup", message)
            self.assertIn(f": >> {missing}", message.strip().splitlines()[-1])
            self.assertFalse(missing.exists())
        missing.touch()
        self.fixture.cli("ledger-check", "--repair")

    def test_missing_first_newer_archive_with_conflicts(self):
        self.rolled()
        for n in (1, 2):
            self.numbered(n).write_bytes(f'{{"ref":"new-{n}"}}\n'.encode())
        self.numbered(4).unlink()
        self.check_gap(self.numbered(4))
        self.assertIn(b"new-1", read(self.path))
        self.assertIn(b"new-2", read(self.path))

    def test_missing_archive_without_conflicts(self):
        self.rolled()
        self.numbered(5).unlink()
        self.check_gap(self.numbered(5))

    def test_wrong_generation_backup_is_rejected_before_first_move(self):
        self.rolled()
        self.numbered(1).write_bytes(b'{"ref":"new"}\n')
        self.numbered(2).write_bytes(Path(ledger._ledger_archives(self.store.path)[0]).read_bytes().splitlines(True)[1])
        before = {p: p.read_bytes() for p in self.path.parent.glob("*.archive-*")}
        with self.assertRaisesRegex(RuntimeError, "already published.*line.*1") as error:
            self.fixture.cli("ledger-check", "--repair")
        self.assertIn(str(self.numbered(2)), str(error.exception))
        self.assertEqual(before, {p: p.read_bytes() for p in self.path.parent.glob("*.archive-*")})

    def test_usage_overlap_holds_before_moving_main(self):
        self.seed(4)
        for stream in (self.store.path, self.store.usage):
            ledger._retain(stream, 10**20)
        self.numbered(1).write_bytes(b'{"ref":"new"}\n')
        usage = Path(f"{self.store.usage}.archive-{1:016d}")
        usage.write_bytes(Path(ledger._ledger_archives(self.store.usage)[0]).read_bytes().splitlines(True)[0])
        with self.assertRaisesRegex(RuntimeError, "already published"):
            self.fixture.cli("ledger-check", "--repair")
        self.assertTrue(self.numbered(1).exists())

    def test_gap_after_fresh_archive_with_retention_off(self):
        self.rolled()
        self.fixture.assets.write_text("preferences: {ledger: {layout: split}}\n")
        self.numbered(5).unlink()
        self.check_gap(self.numbered(5))

    def pending(self):
        self.seed(5)
        rows = [self.numbered(n).read_bytes() for n in range(1, 5)]
        for n in (2, 3, 4):
            self.numbered(n).unlink()
        self.numbered(1).write_bytes(b"".join(rows))
        with patch.object(ledger, "_finish_rollup", side_effect=[None, InterruptedError]), self.assertRaises(InterruptedError):
            ledger._retain(self.store.path, 10**20)
        return rows

    def test_interior_and_rewritten_copies(self):
        rows = self.pending()
        new = rows[0].replace(b'"ref":"0"', b'"ref":"x"')
        self.assertNotEqual(new, rows[0])
        for data, lines in ((rows[1:3], "1, 2"), ([new, *rows, new], "2, 3, 4, 5"), ([new, *rows[1:]], "2, 3, 4")):
            self.numbered(1).write_bytes(b"".join(data))
            with self.assertRaises(RuntimeError) as error:
                self.fixture.cli("ledger-check", "--repair")
            self.assertIn(f"lines {lines}", str(error.exception))
            self.assertEqual(self.numbered(1).read_bytes(), b"".join(data))

    def test_short_unpublished_source_survives(self):
        self.pending()
        self.numbered(1).write_bytes(b'{"event":"select","ref":"new0"}\n')
        self.fixture.cli("ledger-check", "--repair")
        self.assertEqual(read(self.path).count(b"new0"), 1)

    def test_gap_before_first_rollup(self):
        self.seed(5)
        self.fixture.assets.write_text("preferences: {ledger: {layout: split, retention_enabled: true}}\n")
        self.numbered(2).unlink()
        self.check_gap(self.numbered(2))

    def interrupt_shift(self, steps=2):
        self.rolled()
        for n in range(1, 4):
            self.numbered(n).write_bytes(f'{{"ref":"new-{n}"}}\n'.encode())
        rename = os.rename

        def stop(source, target):
            nonlocal steps
            rename(source, target)
            steps -= 1
            if not steps:
                raise InterruptedError

        with patch.object(os, "rename", stop), self.assertRaises(InterruptedError):
            ledger._repair().repair(ledger, self.store)

    def test_copied_repair_resumes(self):
        self.interrupt_shift()
        for segment in list(self.path.parent.glob("ledger.jsonl*")):
            copy = segment.with_name("copy")
            shutil.copy2(segment, copy)
            os.replace(copy, segment)
        self.fixture.cli("ledger-check", "--repair")
        self.assertEqual(self.refs(), ["0", "1", "2", "new-1", "new-2", "new-3", "3", "4", "5", "6"])

    def refs(self):
        return [r["ref"] for _, r in self.store.iter_entries(strict=True) if "ref" in r]

    def interrupted_hold(self):
        with self.assertRaises(RuntimeError) as error:
            self.fixture.cli("ledger-check", "--repair")
        message = str(error.exception)
        self.assertIn("whole ledger family", message)
        self.assertNotIn("Restore missing numbered segments", message)
        return message

    def test_missing_moved_file_invalidates_marker(self):
        self.interrupt_shift()
        self.numbered(9).unlink()
        self.interrupted_hold()

    def test_replaced_moved_file_invalidates_marker(self):
        self.interrupt_shift()
        moved = self.numbered(8)
        original = moved.read_bytes()
        for data in (b"", b"different", original[:-2] + b"x\n"):
            moved.write_bytes(data)
            self.interrupted_hold()

    def test_stale_marker_validates_tail(self):
        self.interrupt_shift(6)
        self.numbered(11).touch()
        self.fixture.assets.write_text("preferences: {ledger: {layout: split}}\n")
        self.check_gap(self.numbered(10))

    def fill_shift_holes(self):
        for n in (5, 6, 7):
            self.assertIn(f": >> {self.numbered(n)}", self.interrupted_hold().splitlines())
            self.numbered(n).touch(exist_ok=False)
        self.fixture.cli("ledger-check", "--repair")

    def test_missing_conflict_does_not_restore_a_moved_archive(self):
        self.interrupt_shift()
        self.numbered(1).unlink()
        self.fill_shift_holes()
        self.assertEqual(self.refs(), ["0", "1", "2", "new-2", "new-3", "3", "4", "5", "6"])

    def test_unmarked_legacy_shift(self):
        self.interrupt_shift()
        index = Path(self.store.path + ".rollup")
        state = json.loads(index.read_text())
        del state["repair"]
        index.write_text(json.dumps(state))
        self.fill_shift_holes()
        self.assertEqual(self.refs(), ["0", "1", "2", "new-1", "new-2", "new-3", "3", "4", "5", "6"])

    def test_published_scan_memory_depends_on_incoming_rows(self):
        self.rolled()
        data = Path(ledger._ledger_archives(self.store.path)[0])
        with data.open("wb") as output:
            for i in range(40_000):
                output.write(f'{{"ref":"r{i}"}}\n'.encode())
        self.numbered(1).write_bytes(b'{"ref":"incoming"}\n')
        tracemalloc.start()
        try:
            ledger._repair().repair(ledger, self.store)
            self.assertLess(tracemalloc.get_traced_memory()[1], 2 * 1024**2)
        finally:
            tracemalloc.stop()

    def test_published_line_report_is_bounded(self):
        self.rolled()
        first = Path(ledger._ledger_archives(self.store.path)[0]).read_bytes().splitlines(True)[0]
        self.numbered(1).write_bytes(first * 60)
        with self.assertRaisesRegex(RuntimeError, "and 40 more"):
            self.fixture.cli("ledger-check", "--repair")

    def test_target_created_between_moves_is_preserved(self):
        self.rolled()
        self.numbered(1).touch()
        original = self.numbered(5).read_bytes()
        rename = os.rename

        def race(source, target):
            rename(source, target)
            if target == str(self.numbered(7)):
                self.numbered(6).write_bytes(b"external")

        with patch.object(os, "rename", race), self.assertRaisesRegex(ValueError, "Repair target"):
            ledger._repair().repair(ledger, self.store)
        self.assertEqual(self.numbered(6).read_bytes(), b"external")
        self.assertEqual(self.numbered(5).read_bytes(), original)
