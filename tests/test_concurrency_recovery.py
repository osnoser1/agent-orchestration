"""Controlled interleavings at the Python engine's persistence boundaries."""

import json
import multiprocessing
import os
from pathlib import Path
import signal
import tempfile
from time import monotonic
import unittest
from unittest.mock import patch

from tests._concurrency_fixture import (
    RECOVERY_TIMEOUT, Fixture, PLAN, isolate_concurrency, processes, receive, row,
)
from tests._orch_test_support import orch

setUpModule = isolate_concurrency


def interrupted_append(fixture, entered, parked, tail):
    ledger = str(fixture.ledger)

    def partial_open(path, mode, **kwargs):
        if path == ledger and mode == "a":
            with open(path, mode, **kwargs) as stream:
                stream.write(tail)
                stream.flush()
            entered.set()
            parked.wait()
        return open(path, mode, **kwargs)

    with patch.object(orch._ledger, "open", partial_open, create=True):
        orch._append_ledger(ledger, row("interrupted"))


def paused_replace(fixture, entered, proceed, cache=None):
    target = cache or fixture.plan
    replace = os.replace

    def before_replace(source, destination):
        if Path(destination) == target:
            entered.set()
            proceed.wait()
        replace(source, destination)

    with patch.object(os, "replace", before_replace):
        if cache is None:
            fixture.cli("item", fixture.plan, "In flight", "--new")
            return None
        rows, _ = fixture.ranking(compare=cache.name.endswith("compare-cache.json"))
        return [entry["ref"] for _, entry in rows]


@unittest.skipUnless(os.name == "posix", "requires POSIX file locks and process signals")
class TestConcurrencyRecovery(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="ao-recovery-")
        self.addCleanup(scratch.cleanup)
        self.fixture = Fixture(Path(scratch.name))
        self.context = multiprocessing.get_context("fork")

    def kill_at_boundary(self, task, *payload):
        entered, parked = self.context.Event(), self.context.Event()
        with processes(task, [(self.fixture, entered, parked, *payload)]) as [(child, _)]:
            self.assertTrue(entered.wait(RECOVERY_TIMEOUT), "writer did not reach the persistence boundary")
            child.kill()
            child.join(RECOVERY_TIMEOUT)
            self.assertEqual(child.exitcode, -signal.SIGKILL)

    def append(self, ref):
        return orch._append_ledger(str(self.fixture.ledger), row(ref), ("event", "repo", "ref"))

    def refs(self):
        return [entry["ref"] for _, entry in orch._ledger_entries(str(self.fixture.ledger), strict=True)]

    def test_reader_skips_partial_and_nul_filled_tails(self):
        for tail in ('{"event":"select"', '\0' * 64):
            with self.subTest(tail=repr(tail[:16])):
                self.fixture.ledger.write_text(json.dumps(row("before")) + "\n", encoding="utf-8")
                self.kill_at_boundary(interrupted_append, tail)
                self.assertEqual(self.refs(), ["before"])
                self.assertFalse(self.append("before"), "lock or dedup state did not recover")

    @unittest.expectedFailure  # #631: append joins the new row to the incomplete line.
    def test_first_append_after_torn_tail_is_visible(self):
        self.assertTrue(self.append("before"))
        self.kill_at_boundary(interrupted_append, '{"event":"select"')
        self.assertTrue(self.append("after"))
        self.assertEqual(self.refs(), ["before", "after"])

    def test_killed_before_plan_replace_preserves_previous_document(self):
        self.kill_at_boundary(paused_replace)
        self.assertEqual(self.fixture.plan.read_text(encoding="utf-8"), PLAN)
        self.fixture.cli("item", self.fixture.plan, "Recovered", "--new")
        self.assertEqual({item["item"] for item in self.fixture.board()["plans"][0]["items"]},
                         {"Seed item", "Recovered"})

    def test_stale_cache_replace_recovers_from_the_canonical_ledger(self):
        self.assertTrue(self.append("before"))
        for kind in ("selection", "compare"):
            with self.subTest(cache=kind):
                compare = kind == "compare"
                cache = self.fixture.ledger.with_suffix(f".jsonl.{kind}-cache.json")
                self.fixture.ranking(compare=compare)
                self.assertTrue(self.append(f"{kind}-middle"))
                entered, proceed = self.context.Event(), self.context.Event()
                with processes(paused_replace, [(self.fixture, entered, proceed, cache)]) as [(_, channel)]:
                    self.assertTrue(entered.wait(RECOVERY_TIMEOUT), "cache writer did not reach atomic replace")
                    self.assertTrue(self.append(f"{kind}-after"))
                    self.fixture.ranking(compare=compare)
                    proceed.set()
                    stale = receive(channel, monotonic() + RECOVERY_TIMEOUT)
                self.assertEqual(stale[-1], f"{kind}-middle")
                rows, _ = self.fixture.ranking(compare=compare)
                self.assertEqual([entry["ref"] for _, entry in rows], self.refs())

    @unittest.expectedFailure  # #632: a stale plan rewrite replaces the newer prose.
    def test_item_preserves_prose_saved_during_replace(self):
        entered, proceed = self.context.Event(), self.context.Event()
        with processes(paused_replace, [(self.fixture, entered, proceed)]) as [(child, channel)]:
            self.assertTrue(entered.wait(RECOVERY_TIMEOUT), "item writer did not reach atomic replace")
            editor_copy = self.fixture.root / "editor-save.md"
            editor_copy.write_text(PLAN.replace("Prose to preserve.", "New prose."), encoding="utf-8")
            os.replace(editor_copy, self.fixture.plan)
            proceed.set()
            receive(channel, monotonic() + RECOVERY_TIMEOUT)
            child.join(RECOVERY_TIMEOUT)
            self.assertEqual(child.exitcode, 0)
        self.assertIn("New prose.", self.fixture.plan.read_text(encoding="utf-8"))
        self.assertIn("In flight", self.fixture.plan.read_text(encoding="utf-8"))
