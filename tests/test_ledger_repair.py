"""Safety checks on repairs of rolled-up ledger streams."""

from pathlib import Path
import os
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
