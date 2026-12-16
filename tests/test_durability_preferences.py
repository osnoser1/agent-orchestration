"""Global durability on the local JSON-RPC path."""

import json
import os
import random
import shutil
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

from tests import test_daemon_durability as worker
from tests._isolation import isolate_module, run_orch
from tests._orch_test_support import ORCH, orch

setUpModule = isolate_module
IDEMPOTENCY = orch._sibling_module("orch_idempotency")


def preferences(mode):
    opposite = "off" if mode == "on" else "on"
    return (f"preferences:\n  daemon:\n    durability: {mode}\nharnesses:\n"
            f"  t3:\n    preferences:\n      daemon:\n        durability: {opposite}\n")


class LocalBatch(worker.BridgeCase):
    def item(self, key, harness):
        raw = self.log(key, key) if key else self.request("severity", method="query")
        item = json.loads(raw)
        item["params"]["harness"] = harness
        if key:
            item["params"]["argv"].extend(["--now", "2026-01-01T00:00:00Z"])
        return item

    def reset(self, mode):
        self.assets(preferences(mode))
        self.env["AO_HOST_ID"] = "fixture"
        self.ledger.unlink(missing_ok=True)
        for path in (self.home / "failing", self.home / "fsync.log"):
            path.unlink(missing_ok=True)
        receipts = self.home / ".idempotency"
        if receipts.exists():
            shutil.rmtree(receipts)

    def count(self):
        path = self.home / "fsync.log"
        calls = path.read_text().splitlines() if path.exists() else []
        path.unlink(missing_ok=True)
        return len(calls)

    def test_query_and_write_in_both_orders(self):
        for mode in ("on", "off"):
            for index in (0, 1):
                with self.subTest(mode=mode, index=index):
                    self.reset(mode)
                    batch = [self.item(None, "t3")]
                    batch.insert(index, self.item("write", "codex"))
                    for attempt in range(2):
                        reply = self.local(json.dumps(batch))
                        self.assertEqual(reply[index]["result"]["status"], 0)
                        with self.subTest(attempt=attempt):
                            self.assertEqual(self.count(), 5 if mode == "on" else 0)
                    self.fail_sync(self.ledger)
                    retry = self.local(json.dumps(batch))[index]
                    if mode == "on":
                        self.assertEqual(retry.get("error", {}).get("code"), -32000, retry)
                        self.assertGreater(self.count(), 0)
                    else:
                        self.assertEqual(retry, reply[index])
                        self.assertEqual(self.count(), 0)

    def test_random_batches_match_individual_requests(self):
        """Freeze the random row identifier so the serialized bytes must match."""
        ids = f"""
import uuid
from pathlib import Path
ledger = Path({str(self.ledger)!r})
uuid.uuid4 = lambda: uuid.UUID(int=1 + (ledger.stat().st_size if ledger.exists() else 0))
"""
        (self.home / "tracer.py").write_text(ids + worker.TRACER)
        rng = random.Random(1009)
        for trial in range(12):
            mode = rng.choice(["on", "off"])
            keys = [None, "a", "a", "b"] + rng.choices([None, "a", "b", "c"], k=rng.randrange(5))
            rng.shuffle(keys)
            harnesses = {key: rng.choice(["codex", "t3"]) for key in keys}
            batch = [self.item(key, harnesses[key]) for key in keys]
            with self.subTest(trial=trial, mode=mode):
                self.reset(mode)
                replies = [self.local(json.dumps(item)) for item in batch]
                for reply in replies:
                    self.assertEqual(reply["result"]["status"], 0)
                expected = replies, self.count(), self.ledger.read_bytes()
                self.assertEqual(len(expected[2].splitlines()), len(set(keys) - {None}))
                self.reset(mode)
                actual = self.local(json.dumps(batch)), self.count(), self.ledger.read_bytes()
                self.assertEqual(actual, expected)


class GlobalPreference(unittest.TestCase):
    def test_overlay_warning_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "assets.yaml"
            path.write_text(preferences("on") + "  codex: {preferences: {daemon: {durability: off}}}\n")
            notes = orch._assets_check._harness_issues(orch, orch._read_assets(path), [])
            rc, output = run_orch(orch, ORCH, ["check", "--assets", str(path)], tmp, dict(os.environ))
            self.assertEqual(rc, 0, output)
            for message in ("\n".join(notes), output):
                with self.subTest(message=message):
                    self.assertEqual(message.count("preferences.daemon.durability"), 1)
                    self.assertIn("global", message)

    def test_first_decision_survives_assets_change(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(IDEMPOTENCY, "_durable", None, create=True):
            path = Path(tmp) / "assets.yaml"
            path.write_text(preferences("on"))
            self.assertTrue(IDEMPOTENCY._local_durable(orch, str(path)))
            path.write_text(preferences("off"))
            self.assertTrue(IDEMPOTENCY._local_durable(orch, str(path)))

    def test_real_reader_for_split_keys_and_unicode_spaces(self):
        for key in ("durability\n      ", '"durability" # sync\n      ', "durability\u00a0", "durability\u2009",
                    "durability\u00a0# sync\n      ", "durability\u2009# sync\n      "):
            self.check_reader(f"preferences:\n  daemon: {{mode: on, {key}: on}}\n", True, True)

    def test_only_ascii_indented_comments_skip_reader(self):
        self.check_reader(" \t# durability: on\n", False, False)
        self.check_reader("preferences:\n  daemon:\n    durability: off\n", True, False)
        for space in ("\u00a0", "\u2009"):
            self.check_reader(space + "# durability\n", True, False)

    def check_reader(self, text, parsed, enabled):
        with self.subTest(text=text), tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "assets.yaml"
            path.write_text(text)
            with patch.object(IDEMPOTENCY, "_durable", None, create=True), \
                    patch.object(orch._assets, "_parse_assets", wraps=orch._assets._parse_assets) as reader:
                self.assertIs(IDEMPOTENCY._local_durable(orch, str(path)), enabled)
                self.assertEqual(reader.call_count, int(parsed))
