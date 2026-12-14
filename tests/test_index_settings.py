"""Admission and rollback for private ledger sessions."""

from contextlib import redirect_stderr
import io
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from tests._isolation import isolate_module
from tests._orch_test_support import orch

setUpModule = isolate_module
ledger = orch._ledger
index = orch._sibling_module("orch_projection")


class IndexSettings(TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, AO_LEDGER_INDEX="", AO_ENGINE="hybrid", AO_NATIVE="",
                                        XDG_STATE_HOME=str(Path.home() / "state")))
        self.assets = Path.home() / "settings.yaml"
        self.args = SimpleNamespace(assets=str(self.assets))
        self.entry = Path.home() / "orch-native"
        self.entry.write_bytes(b"\x7fELF" if sys.platform == "linux" else b"\xcf\xfa\xed\xfe")
        self.entry.chmod(0o700)

    def test_defaults_and_overrides(self):
        self.assets.write_text("preferences: {}\n")
        with ledger.command_settings(orch, self.args, native_entry=self.entry):
            projection = ledger.backend("test").projection()
            self.assertTrue(projection.native)
            self.assertEqual(projection.options, index.DEFAULTS)
            self.assertFalse(ledger.WRITES_ENABLED)
        self.assets.write_text("preferences:\n  ledger:\n    index_timeout_ms: 350\n    index_retry_min_us: 7\n"
                               "    index_retry_max_us: 7\n    index_rebuild_attempts: 3\n")
        with ledger.command_settings(orch, self.args, native_entry=self.entry):
            self.assertEqual(ledger.backend("test").projection().options, dict(
                index=True, index_timeout_ms=350, index_retry_min_us=7, index_retry_max_us=7, index_rebuild_attempts=3))

    def test_invalid_settings_scan_and_name_the_key(self):
        for key, value in (("index", 1), ("index_timeout_ms", 0), ("index_retry_min_us", 501),
                           ("index_retry_max_us", 49), ("index_rebuild_attempts", False),
                           ("index_retry_max_us", 1.5), ("index_retry_min_us", -1)):
            with self.subTest(key=key, value=value), redirect_stderr(io.StringIO()) as warning:
                assets = {"preferences": {"ledger": {key: value}}}
                valid = {k: check for k, _, check, _ in ledger.ledger_preference_fields(orch, assets)}
                self.assertFalse(valid["ledger."+key](value))
                self.assertIsNone(index.resolve_index(orch, assets, self.entry))
                self.assertIn("preferences.ledger."+key, warning.getvalue())
                self.assertIn("AO_LEDGER_INDEX=0", warning.getvalue())
        with patch.dict(os.environ, AO_LEDGER_INDEX="bad"), redirect_stderr(io.StringIO()) as warning:
            self.assets.write_text("preferences: {}\n")
            with ledger.command_settings(orch, self.args):
                for _ in range(2):
                    self.assertIsNone(ledger.backend("test").projection())
            self.assertEqual(warning.getvalue().count("AO_LEDGER_INDEX=0"), 1)

    def test_pins_and_untrusted_entry(self):
        with patch.dict(os.environ, AO_LEDGER_INDEX="1", PATH=str(Path.home())), patch.object(
                orch._check_module, "source_available", return_value=False):
            for preferences in ({"ledger": {"index": False}}, {"runtime": {"engine": "python"}},
                                {"runtime": {"native": False}}):
                self.assertIsNone(index.resolve_index(orch, {"preferences": preferences}, self.entry))
            self.assertIsNone(index.resolve_index(orch, {}, self.entry.name))
            self.entry.chmod(0o777)
            self.assertIsNone(index.resolve_index(orch, {}, self.entry))
            with patch.dict(os.environ, AO_ENGINE="python"):
                self.assertIsNone(index.resolve_index(orch, {"preferences": {"runtime": {"engine": "ts"}}}))

    def test_darwin_requires_a_local_disk_mount(self):
        home = Path.home()
        with patch.object(index.subprocess, "run") as mount:
            for device, flags in (("host:/home", "nfs"), ("/dev/disk1", "apfs, journaled")):
                mount.return_value.stdout = f"{device} on {home} ({flags})"
                self.assertEqual(index.darwin_devices(time.monotonic() + 5), set())
            mount.return_value.stdout = f"/dev/disk1s1 on {home} (apfs, local, journaled)"
            self.assertEqual(index.darwin_devices(time.monotonic() + 5), {home.stat().st_dev})
            self.assertEqual(mount.call_args.args[0], ["/sbin/mount"])

    def test_no_node_writer(self):
        with patch.dict(os.environ, AO_NATIVE="0"), patch.object(orch._check_module, "source_available", return_value=True):
            projection = index.resolve_index(orch, {}, self.entry)
        self.assertFalse(projection.native)
        self.enterContext(patch.object(ledger, "WRITES_ENABLED", True))
        with ledger.ledger_settings(index=lambda: projection), patch.object(index, "Wire", side_effect=AssertionError):
            store = ledger.backend(Path.home() / "source")
            self.assertTrue(store.append_decision(dict(event="select", idempotency_key="one")))
            self.assertEqual(store.append_usage([(dict(event="usage", run_key="a", role="unknown"), False)], 1, "t")[0], 1)
            self.assertEqual(ledger._ledger_attempt(store.path, "app", "one", "implementer", {}), {})

    def test_unpromoted_hybrid_write_never_opens_sqlite(self):
        self.assets.write_text("preferences:\n  runtime:\n    engine: hybrid\n")
        path = Path.home() / "unpromoted"
        cache = Path.home() / "unused"
        with patch.dict(os.environ, XDG_CACHE_HOME=str(cache)), patch.object(index.subprocess, "Popen") as start, \
                patch.object(index, "resolve_index", side_effect=AssertionError), patch.object(index, "directory", side_effect=AssertionError), \
                ledger.command_settings(orch, self.args, native_entry=self.entry):
            store = ledger.backend(path)
            self.assertTrue(store.append_decision(dict(event="select", ref="x", idempotency_key="x")))
            self.assertTrue(store.append_decision(dict(event="complete", ref="x"), dedup_keys=("ref", "event")))
            batch = [(dict(event="usage", run_key="x", role="unknown"), False)]
            self.assertEqual(store.append_usage(batch, 1, "t"), (1, 0, 0, 0, 1, False))
            start.assert_not_called()
            self.assertFalse(cache.exists())
            self.assertEqual(list(path.parent.glob(path.name + "*.sqlite*")), [])
