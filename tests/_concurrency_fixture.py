"""Isolated process fixtures and calibration for the Python concurrency contract."""

from contextlib import contextmanager
import json
import math
import multiprocessing
import os
from pathlib import Path
import random
import subprocess
import sys
from time import monotonic, perf_counter
import traceback
import unittest
from unittest.mock import patch

from tests._isolation import isolate_module, run_orch
from tests._orch_test_support import ORCH, orch

NOW = "2026-11-20T21:00:00Z"
BASE_ROWS = 3200
TIERS = {"pr": (8, 1), "nightly": (32, 10), "weekly": (128, 100)}
FLEETS = (3, 30, 100, 300)
PHASE_TIMEOUTS = {"pr": 60, "nightly": 180, "weekly": 600}
RECOVERY_TIMEOUT = 30
PLAN = """# Fixture plan

## Current state

Prose to preserve.

### Items

| Item | State | PR / issue | Needs owner |
| --- | --- | --- | --- |
| Seed item | pending | | no |

## Next steps

Keep this paragraph.
"""


def isolate_concurrency():
    isolate_module()
    home = Path.home()
    workspace = patch.dict(os.environ, AO_LEDGER_CACHE="1", XDG_CACHE_HOME=str(home / "cache"),
                           XDG_STATE_HOME=str(home / "state"), XDG_DATA_HOME=str(home / "data"))
    workspace.start()
    unittest.addModuleCleanup(workspace.stop)


def phase_timeout(tier, probe):
    startup = probe["startup_p95"]
    multiplier = 2 if startup >= .050 else 1.5 if startup >= .025 else 1
    return PHASE_TIMEOUTS[tier] * multiplier


def percentile(samples, fraction=.95):
    return sorted(samples)[math.ceil(len(samples) * fraction) - 1]


def calibration(root):
    sync = []
    with (root / "calibration").open("wb", buffering=0) as sample:
        for _ in range(40):
            sample.write(bytes(4096))
            start = perf_counter()
            os.fsync(sample.fileno())
            sync.append(perf_counter() - start)
    startup = []
    for _ in range(20):
        start = perf_counter()
        subprocess.run([sys.executable, "-S", "-c", "pass"], check=True)
        startup.append(perf_counter() - start)
    return {"fsync_p50": percentile(sync, .5), "fsync_p95": percentile(sync),
            "startup_p95": percentile(startup), "load": os.getloadavg()}


def row(ref, repo="fixture-0"):
    return {"event": "select", "repo": repo, "ref": ref, "ts": NOW, "role": "implementer",
            "provider": "fixture", "model": "fixture-model", "effort": "medium",
            "complexity": "standard", "risk": "low"}


def write_rows(path, count):
    with path.open("w", encoding="utf-8") as stream:
        for index in range(count):
            record = row(f"seed-{index}", f"fixture-{index % max(FLEETS)}")
            if index % 32 == 0:
                record.update(event="usage", run_key=record["ref"], input_tokens=400, output_tokens=80)
            stream.write(json.dumps(record, separators=(",", ":")) + "\n")


class Fixture:
    def __init__(self, root):
        self.root = root
        self.assets = root / "assets.yaml"
        self.ledger = root / "ledger.jsonl"
        self.plans = root / "plans"
        self.plans.mkdir(parents=True)
        self.plan = self.plans / "fixture-0.md"
        self.plan.write_text(PLAN, encoding="utf-8")
        self.assets.write_text("version: 1\nproviders: []\n", encoding="utf-8")

    def cli(self, *args):
        rc, out = run_orch(orch, ORCH, [*map(str, args), "--assets", str(self.assets), "--now", NOW],
                           self.root, dict(os.environ))
        if rc:
            raise RuntimeError(f"{args[0]} exited {rc}: {out}")
        return out

    def board_plans(self, *args):
        plans, cursors = [], set()
        continuation = ()
        while True:
            page = json.loads(self.cli("board", "--json", "--full", "--fields", "plans", *args, *continuation))
            rows = page["data"]["plans"]
            if any(plan.get("omitted") for plan in rows):
                raise AssertionError("fixture plan exceeds the board limit")
            plans.extend(rows)
            cursor = page["next_cursor"]
            if cursor is None:
                return plans
            if cursor in cursors:
                raise AssertionError(f"board repeated cursor {cursor}")
            cursors.add(cursor)
            continuation = ("--cursor", cursor)

    def ranking(self, compare=False):
        history = orch._sibling_module("orch_selection_history")
        usage = {} if compare else None
        rows = list(history.ranking_rows(orch, str(self.ledger), usage=usage, usage_until=orch.get_now(NOW)))
        return rows, None if usage is None else {key: tuple(value) for key, value in usage.items()}


class LockMetrics:
    def __init__(self):
        self.acquired = []
        self.samples = []
        self.scanned = {}
        self.syncs = 0

    @contextmanager
    def measure(self):
        ledger = orch._ledger
        lock = ledger._file_lock
        lines = ledger._ledger_lines
        fsync = os.fsync

        @contextmanager
        def measured_lock(path):
            start = perf_counter()
            with lock(path):
                acquired = perf_counter()
                self.acquired.append((sys._getframe(2).f_code.co_name, path))
                try:
                    yield
                finally:
                    self.acquired.pop()
                    self.samples.append((Path(path).name, acquired - start, perf_counter() - acquired))

        def measured_lines(path):
            for line in lines(path):
                if self.acquired:
                    owner = tuple(caller for caller, _ in self.acquired)
                    self.scanned[owner] = self.scanned.get(owner, 0) + 1
                yield line

        def measured_fsync(fd):
            if any(Path(path).name == "ledger.jsonl.lock" for _, path in self.acquired):
                self.syncs += 1
            fsync(fd)

        with (patch.object(ledger, "_file_lock", measured_lock),
              patch.object(orch, "_file_lock", measured_lock),
              patch.object(ledger, "_ledger_lines", measured_lines),
              patch.object(os, "fsync", measured_fsync)):
            yield


def worker_result(channel, task, args):
    try:
        channel.send(("ok", task(*args)))
    except BaseException:
        channel.send(("error", traceback.format_exc()))
    finally:
        channel.close()


@contextmanager
def processes(task, arguments):
    ctx = multiprocessing.get_context("fork")
    children = []
    try:
        for args in arguments:
            reader, writer = ctx.Pipe(duplex=False)
            child = ctx.Process(target=worker_result, args=(writer, task, args))
            try:
                child.start()
            except BaseException:
                reader.close()
                raise
            finally:
                writer.close()
            children.append((child, reader))
        yield children
    finally:
        for child, _ in children:
            if child.is_alive():
                child.kill()
        for child, reader in children:
            child.join()
            child.close()
            reader.close()


def receive(channel, deadline):
    if not channel.poll(max(0, deadline - monotonic())):
        raise AssertionError("concurrency worker timed out")
    try:
        kind, value = channel.recv()
    except EOFError as exc:
        raise AssertionError("concurrency worker exited without a result") from exc
    if kind != "ok":
        raise AssertionError(value)
    return value


def poisson_offsets(count, startup_p95):
    randomizer = random.Random(592)
    offsets = [0.]
    for _ in range(count - 1):
        offsets.append(offsets[-1] + randomizer.expovariate(1 / startup_p95))
    return offsets
