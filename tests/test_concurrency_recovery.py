"""Controlled interleavings at the Python engine's persistence boundaries."""

from contextlib import contextmanager
import json
import multiprocessing
from multiprocessing.connection import wait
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
        if path == ledger and mode in ("a", "a+"):
            with open(path, mode, **kwargs) as stream:
                stream.write(tail)
                stream.flush()
            entered.set()
            parked.wait()
        return open(path, mode, **kwargs)

    with patch.object(orch._ledger, "open", partial_open, create=True):
        orch._append_ledger(ledger, row("interrupted"))


@contextmanager
def pause_before_replace(target, entered, proceed):
    replace = os.replace

    def before_replace(source, destination):
        if Path(destination) == target:
            entered.set()
            proceed.wait()
        replace(source, destination)

    with patch.object(os, "replace", before_replace):
        yield


def paused_replace(fixture, entered, proceed, cache=None):
    with pause_before_replace(cache or fixture.plan, entered, proceed):
        if cache is None:
            fixture.cli("item", fixture.plan, "In flight", "--new")
            return None
        rows, _ = fixture.ranking(compare=cache.name.endswith("compare-cache.json"))
        return [entry["ref"] for _, entry in rows]


def paused_item(fixture, entered, proceed):
    # The staged plan is complete. Pause before the revision check, outside os.replace.
    chmod = os.chmod

    def staged(path, mode):
        chmod(path, mode)
        if Path(path).parent == fixture.plans:
            entered.set()
            proceed.wait()

    with patch.object(os, "chmod", staged):
        fixture.cli("item", fixture.plan, "In flight", "--new")


def write_resource(fixture, resource, writer):
    if resource == "usage":
        entry = {"event": "usage", "run_key": "once", "role": "unknown"}
        with orch._ledger.ledger_settings(layout="split"):
            return orch._append_usage(fixture.ledger, [(entry, False)], 2, "2026-11-20T21:00:00Z")[:2]
    if resource == "ledger":
        return orch._append_ledger(str(fixture.ledger), row("shared"), ("event", "repo", "ref"))
    if resource == "plan":
        return fixture.cli("item", fixture.plan, writer, "--new")
    return fixture.cli("status", writer, "low")


def parked_writer(fixture, resource, entered, proceed):
    if resource not in ("ledger", "usage"):
        target = fixture.plan if resource == "plan" else fixture.assets
        with pause_before_replace(target, entered, proceed):
            return write_resource(fixture, resource, "first")

    def pause_before_append(path, mode="r", **kwargs):
        target = str(fixture.ledger) + (".usage.jsonl" if resource == "usage" else "")
        if path == target and mode in ("a", "a+"):
            entered.set()
            proceed.wait()
        return open(path, mode, **kwargs)

    with patch.object(orch._ledger, "open", pause_before_append, create=True):
        return write_resource(fixture, resource, "first")


def competing_writer(fixture, resource, contention, lock_name):
    import fcntl

    flock = fcntl.flock

    def observe_attempt(fd, operation):
        descriptor = fd if isinstance(fd, int) else fd.fileno()
        if operation != fcntl.LOCK_EX or not os.path.samestat(os.fstat(descriptor), lock_name.stat()):
            return flock(fd, operation)
        try:
            flock(fd, operation | fcntl.LOCK_NB)
        except BlockingIOError:
            contention.send("blocked")
            return flock(fd, operation)
        contention.send("acquired")

    with patch.object(fcntl, "flock", observe_attempt):
        return write_resource(fixture, resource, "second")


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
        return [entry["ref"] for _, entry in orch._ledger.backend(str(self.fixture.ledger)).iter_entries(strict=True)]

    def test_reader_skips_partial_and_nul_filled_tails(self):
        for tail in ('{"event":"select"', '\0' * 64):
            with self.subTest(tail=repr(tail[:16])):
                self.fixture.ledger.write_text(json.dumps(row("before")) + "\n", encoding="utf-8")
                self.kill_at_boundary(interrupted_append, tail)
                self.assertEqual(self.refs(), ["before"])
                self.assertFalse(self.append("before"), "lock or dedup state did not recover")

    def test_first_append_after_torn_tail_is_visible(self):
        self.assertTrue(self.append("archived"))
        self.assertTrue(orch._ledger._rotate_ledger(str(self.fixture.ledger), 1))
        for tail in ('{"event":"select"', '\0' * 64):
            with self.subTest(tail=repr(tail[:16])):
                self.fixture.ledger.write_text(json.dumps(row("before")) + "\n", encoding="utf-8")
                self.kill_at_boundary(interrupted_append, tail)
                self.assertTrue(self.append("after"))
                self.assertEqual(self.refs(), ["archived", "before", "after"])
                self.assertFalse(self.append("after"))

    def test_killed_before_plan_replace_preserves_previous_document(self):
        self.kill_at_boundary(paused_replace)
        self.assertEqual(self.fixture.plan.read_text(encoding="utf-8"), PLAN)
        self.fixture.cli("item", self.fixture.plan, "Recovered", "--new")
        self.assertEqual({item["item"] for item in self.fixture.board_plans()[0]["items"]},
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

    def test_item_preserves_prose_saved_during_replace(self):
        entered, proceed = self.context.Event(), self.context.Event()
        with processes(paused_item, [(self.fixture, entered, proceed)]) as [(child, channel)]:
            self.assertTrue(entered.wait(RECOVERY_TIMEOUT), "item writer did not reach atomic replace")
            editor_copy = self.fixture.root / "editor-save.md"
            editor_copy.write_text(PLAN.replace("Prose to preserve.", "New prose.\nAnother line."), encoding="utf-8")
            os.replace(editor_copy, self.fixture.plan)
            proceed.set()
            receive(channel, monotonic() + RECOVERY_TIMEOUT)
            child.join(RECOVERY_TIMEOUT)
            self.assertEqual(child.exitcode, 0)
        plan = self.fixture.plan.read_text(encoding="utf-8")
        self.assertIn("In flight", plan)
        self.assertIn("New prose.", plan)
        self.assertNotIn("Prose to preserve.", plan)

    def test_item_leaves_conflicting_or_repeated_saves_intact(self):
        for change in ("Seed item", "Prose to preserve."):
            with self.subTest(change=change):
                self.fixture.plan.write_text(PLAN, encoding="utf-8")
                saves = []
                chmod = os.chmod

                def save_during_staging(path, mode, chmod=chmod, change=change, saves=saves):
                    chmod(path, mode)
                    if Path(path).parent == self.fixture.plans:
                        saves.append(PLAN.replace(change, f"Editor save {len(saves)}"))
                        self.fixture.plan.write_text(saves[-1], encoding="utf-8")

                with patch.object(os, "chmod", save_during_staging):
                    with self.assertRaisesRegex(RuntimeError, "action: .*retry"):
                        self.fixture.cli("item", self.fixture.plan, "In flight", "--new")
                self.assertEqual(len(saves), 1 if change == "Seed item" else 2)
                self.assertEqual(self.fixture.plan.read_text(encoding="utf-8"), saves[-1])
                self.assertFalse(list(self.fixture.plans.glob(".orch-*")))

    def test_competing_writers_wait_at_each_storage_boundary(self):
        files = {"ledger": ("ledger.jsonl.lock", self.fixture.root),
                 "usage": ("ledger.jsonl.usage.jsonl.lock", self.fixture.root),
                 "plan": ("fixture-0.md.items.lock", self.fixture.plans),
                 "assets": ("assets.yaml.lock", self.fixture.root)}
        for resource, (name, directory) in files.items():
            with self.subTest(resource=resource):
                first, second = self.run_competing_writers(resource, directory / name)
                if resource == "ledger":
                    self.assertEqual((first, second, self.refs()), (True, False, ["shared"]))
                elif resource == "usage":
                    self.assertEqual((first, second), ((1, 0), (0, 1)))
                    self.assertEqual([e.get("run_key") for _, e in orch._ledger.backend(self.fixture.ledger).iter_entries()
                                      if e["event"] == "usage"], ["once"])
                elif resource == "plan":
                    items = self.fixture.board_plans()[0]["items"]
                    self.assertCountEqual([item["item"] for item in items], ["Seed item", "first", "second"])
                else:
                    assets = orch.load_yaml(self.fixture.assets.read_text(encoding="utf-8"))
                    providers = [(provider["id"], provider["status"]) for provider in assets["providers"]]
                    self.assertCountEqual(providers, [("first", "low"), ("second", "low")])

    def run_competing_writers(self, resource, lock):
        entered, proceed = self.context.Event(), self.context.Event()
        with processes(parked_writer, [(self.fixture, resource, entered, proceed)]) as [(_, first)]:
            self.assertTrue(entered.wait(RECOVERY_TIMEOUT), "first writer did not reach the persistence boundary")
            reader, writer = self.context.Pipe(duplex=False)
            with reader, writer:
                with processes(competing_writer, [(self.fixture, resource, writer, lock)]) as [(_, second)]:
                    ready = wait((reader, second), RECOVERY_TIMEOUT)
                    if second in ready:
                        receive(second, monotonic())  # Surface a harness failure before checking the lock.
                    self.assertIn(reader, ready, f"{resource}: competing writer never waited on the lock")
                    self.assertEqual(reader.recv(), "blocked",
                                     f"{resource}: competing writer acquired the lock before release")
                    proceed.set()
                    deadline = monotonic() + RECOVERY_TIMEOUT
                    return receive(first, deadline), receive(second, deadline)
