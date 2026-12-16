"""Durability checks for ledger alias migration through the CLI."""

import errno
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from tests._isolation import bind_orch, isolate_module
from tests._orch_test_support import orch
from tests._usage_fixture import NOW, ORCH, UsageTestsFixture

setUpModule = isolate_module


class MigrationDurabilityTests(UsageTestsFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.migrate = bind_orch(ORCH, self.root, "--assets", str(self.assets), "--ledger", str(self.ledger), "--now", NOW)
        self.usage = Path(orch._ledger.backend(self.ledger).usage)
        self.ledger.write_bytes(b'{"event":"friction","repo":"old","severity":"P3","ref":"one"}\n')
        self.configure(repo_aliases={"old": "example"})

    def seed_split(self):
        self.configure(layout="split", repo_aliases={"old": "example"})
        self.usage.write_bytes(b'{"event":"usage","repo":"old","run_key":"one"}\n')

    def trace_migration(self, changed):
        events = []
        fsync, replace = os.fsync, os.replace
        folder = self.root.stat()

        def sync(fd):
            info = os.fstat(fd)
            if os.path.samestat(info, folder):
                events.append(("sync directory",))
            else:
                events.append(("sync file", info.st_ino, info.st_size))
            fsync(fd)

        def publish(source, target):
            info = os.stat(source)
            events.append(("replace", Path(target), info.st_ino, info.st_size))
            replace(source, target)

        with patch.object(os, "fsync", sync), patch.object(os, "replace", publish):
            rc, output = self.migrate("ledger-check", "--migrate")
        self.assertEqual(rc, 0, output)
        self.assertIn(f"migrated: {len(changed)} row(s)", output)
        replacements = [event for event in events if event[0] == "replace"]
        self.assertCountEqual([target for _, target, _, _ in replacements], changed)
        for event in replacements:
            _, target, inode, size = event
            self.assertIn(b'"repo":"example"', target.read_bytes())
            self.assertIn(("sync file", inode, size), events[:events.index(event)])
        directory_syncs = [index for index, event in enumerate(events) if event == ("sync directory",)]
        if replacements:
            self.assertEqual(len(directory_syncs), 1, events)
            self.assertGreater(directory_syncs[0], max(events.index(event) for event in replacements))
        else:
            self.assertEqual(events, [("sync directory",)])

    def test_migrate_syncs_before_replacing(self):
        self.trace_migration([self.ledger])
        self.trace_migration([])

    def test_split_migrate_syncs_both_streams_before_replacing(self):
        self.seed_split()
        self.trace_migration([self.ledger, self.usage])

    def test_migrate_fsync_failure_preserves_originals_and_cleans_up(self):
        self.seed_split()
        originals = {path: path.read_bytes() for path in (self.ledger, self.usage)}
        fsync = os.fsync

        def fail_usage_sync(fd):
            info = os.fstat(fd)
            for staged in self.root.glob(".orch-*"):
                if os.path.samestat(info, staged.stat()) and b'"event":"usage"' in staged.read_bytes():
                    raise OSError(errno.EIO, "injected migration fsync failure")
            fsync(fd)

        with patch.object(os, "fsync", fail_usage_sync):
            rc, output = self.migrate("ledger-check", "--migrate")
        self.assertEqual(rc, 1, output)
        self.assertIn("ledger: injected migration fsync failure", output)
        self.assertIn("resolve the ledger I/O error and rerun", output)
        self.assertEqual({path: path.read_bytes() for path in originals}, originals)
        self.assertEqual(list(self.root.glob(".orch-*")), [])

    def test_migrate_syncs_changed_ledger_before_unchanged_usage(self):
        self.seed_split()
        unchanged = self.usage.read_bytes().replace(b'"old"', b'"example"')
        self.usage.write_bytes(unchanged)
        self.trace_migration([self.ledger])
        self.assertEqual(self.usage.read_bytes(), unchanged)

    def test_migrate_syncs_archived_segments_before_replacing(self):
        archive = Path(f"{self.ledger}.archive-0000000000000001")
        self.ledger.rename(archive)
        self.ledger.write_bytes(b'{"event":"friction","repo":"old","severity":"P3","ref":"two"}\n')
        self.trace_migration([archive, self.ledger])

    def test_directory_sync_failure_reports_publication_and_retries_sync(self):
        fsync = os.fsync
        folder = self.root.stat()

        def fail_directory(fd):
            if os.path.samestat(os.fstat(fd), folder):
                raise OSError(errno.EIO, "injected directory failure")
            fsync(fd)

        with patch.object(os, "fsync", fail_directory):
            rc, output = self.migrate("ledger-check", "--migrate")
            self.assertEqual(rc, 1, output)
            self.assertIn(b'"repo":"example"', self.ledger.read_bytes())
            self.assertIn("migration applied", output)
            self.assertIn("durability unconfirmed", output)
            self.assertIn("action: restore directory access and rerun", output)
            self.assertIn("ledger-check --migrate", output)
            rc, output = self.migrate("ledger-check", "--migrate")
            self.assertEqual(rc, 1, output)
            self.assertIn("durability unconfirmed", output)
        self.trace_migration([])

    def test_partial_migration_syncs_folder_if_later_replace_fails(self):
        self.seed_split()
        replace = os.replace
        original = self.usage.read_bytes()

        def fail_second(source, target):
            if Path(target) == self.usage:
                raise OSError(errno.EIO, "injected replace failure")
            replace(source, target)

        ledger = orch._ledger
        with patch.object(os, "replace", fail_second), patch.object(
            ledger, "_sync_directory", wraps=ledger._sync_directory
        ) as sync:
            rc, output = self.migrate("ledger-check", "--migrate")
        self.assertEqual(rc, 1, output)
        self.assertIn("injected replace failure", output)
        self.assertIn(b'"repo":"example"', self.ledger.read_bytes())
        self.assertEqual(self.usage.read_bytes(), original)
        sync.assert_called_once_with(str(self.root.resolve()))
