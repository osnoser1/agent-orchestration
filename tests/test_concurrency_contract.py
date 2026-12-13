"""Multi-process contract for the current Python engine (see issue #592)."""

from collections import Counter, defaultdict
import json
import multiprocessing
from multiprocessing.connection import wait
import os
from pathlib import Path
from time import monotonic, perf_counter, sleep
import tempfile
import unittest
from unittest.mock import patch

from tests._concurrency_fixture import (
    BASE_ROWS, FLEETS, NOW, PLAN, RECOVERY_TIMEOUT, TIERS, Fixture, LockMetrics, calibration, isolate_concurrency,
    percentile, phase_timeout, poisson_offsets, processes, receive, row, write_rows,
)
from tests._orch_test_support import orch

# A hosted PR runner measured a 416 ms plan hold alongside a 3 ms hold in the burst phase.
SCHEDULING_ALLOWANCE_SECONDS = 1.

setUpModule = isolate_concurrency


def arrive(barrier, timeout, delay):
    barrier.wait(timeout)
    if delay:
        sleep(delay)  # Model Poisson arrivals at each shared resource.


def contended_writer(path, channel):
    # Force an append after every optimistic scan, independent of machine speed.
    metrics = LockMetrics()
    lines = orch._ledger._ledger_lines

    def raced(source):
        yield from lines(source)
        if source == str(path) and not metrics.acquired:
            channel.send("scanned")
            channel.recv()

    with metrics.measure(), patch.object(orch._ledger, "_ledger_lines", raced):
        return orch._append_ledger(path, dict(row("shared"), outcome="done"), ("event", "ref"), latest_field="outcome")


def mixed_worker(fixture, barriers, timeout, index, delay):
    ledger_start, plan_start, assets_start = barriers
    arrive(ledger_start, timeout, delay)
    ledger = str(fixture.ledger)
    if index < 0:
        snapshots = []
        for _ in range(2):
            rows, usage = fixture.ranking(compare=index == -2)
            refs = [record["ref"] for _, record in rows if record["ref"].startswith("writer-")]
            assets = orch.load_yaml(fixture.assets.read_text(encoding="utf-8"))
            plan = fixture.plan.read_text(encoding="utf-8")
            snapshots.append((refs, list(usage or {}), assets["version"], "Keep this paragraph." in plan))
        return snapshots

    metrics = LockMetrics()
    with metrics.measure():
        orch._append_ledger(ledger, row(f"writer-{index}"), ("event", "repo", "ref"))
        orch._append_ledger(ledger, row("shared"), ("event", "repo", "ref"))
        orch._append_usage(ledger, [({"event": "usage", "run_key": "shared-usage", "role": "implementer"}, False)],
                           BASE_ROWS * 100 + 1, NOW)
        arrive(plan_start, timeout, delay)
        fixture.cli("item", fixture.plan, f"Writer {index}", "--new")
        arrive(assets_start, timeout, delay)
        fixture.cli("status", f"fixture-{index}", "low")
    return metrics.samples, metrics.scanned, metrics.syncs


def report_metrics(tier, arrival, writers, scale, probe, timeout, samples):
    floor = probe["startup_p95"]
    deadline_budget = .75 * timeout
    for lock, timings in sorted(samples.items()):
        wait, hold = map(percentile, zip(*timings))
        commit = percentile([wait_time + hold_time for wait_time, hold_time in timings])
        # The existing ledger scan is linear in the fixture size. Other locks keep the same envelope at every scale.
        ledger_lock = lock == "ledger.jsonl.lock"
        limits = (4 * writers * scale, 12 * scale, 5 * writers * scale) if ledger_lock else (
            12 * writers, max(12, writers), 14 * writers)
        budgets = tuple(min(max(limit * floor, SCHEDULING_ALLOWANCE_SECONDS), deadline_budget)
                        for limit in limits)
        ratios = tuple(elapsed / floor for elapsed in (wait, hold, commit))
        print(f"concurrency {tier} {arrival} {lock}: "
              f"wait/hold/commit p95 ms={wait * 1000:.2f}/{hold * 1000:.2f}/{commit * 1000:.2f}, "
              f"ratios={tuple(round(value, 2) for value in ratios)}, "
              f"limits_ms={tuple(round(budget * 1000, 2) for budget in budgets)}", flush=True)
        for metric, duration, budget in zip(("wait", "hold", "commit"), (wait, hold, commit), budgets):
            if duration > budget:
                raise AssertionError(f"{tier}/{arrival} {lock} {metric} p95 {duration * 1000:.2f} ms "
                                     f"> {budget * 1000:.2f} ms")


@unittest.skipUnless(os.name == "posix", "requires POSIX file locks and process signals")
class TestConcurrencyContract(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="ao-concurrency-")
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)

    def test_writer_under_sustained_contention_completes(self):
        path = self.root / "ledger.jsonl"
        write_rows(path, BASE_ROWS)
        parent, child = multiprocessing.get_context("fork").Pipe()
        deadline = monotonic() + RECOVERY_TIMEOUT
        with parent, child, processes(contended_writer, [(path, child)]) as [(_, result)]:
            scans = 0
            while parent in wait((parent, result), max(0, deadline - monotonic())):
                self.assertEqual(parent.recv(), "scanned")
                scans += 1
                self.assertLessEqual(scans, 2, "writer is still retrying under sustained contention")
                orch._append_ledger(path, dict(row("shared"), outcome="pending"))
                parent.send("appended")
            self.assertTrue(receive(result, deadline))
        self.assertEqual(scans, 2)
        self.assertEqual([r["outcome"] for _, r in orch._ledger.backend(path).iter_entries() if r["ref"] == "shared"],
                         ["pending"] * scans + ["done"])

    def test_mixed_writers_and_readers(self):
        tier = os.getenv("AO_CONCURRENCY_TIER", "pr")
        self.assertIn(tier, TIERS, "set AO_CONCURRENCY_TIER to pr, nightly, or weekly")
        writers, scale = TIERS[tier]
        probe = calibration(self.root)
        timeout = phase_timeout(tier, probe)
        print(f"concurrency {tier}: calibration seconds={probe}", flush=True)
        for arrival, offsets in (("burst", [0.] * writers),
                                 ("poisson", poisson_offsets(writers, probe["startup_p95"]))):
            with self.subTest(tier=tier, arrival=arrival):
                start = perf_counter()
                fixture = Fixture(self.root / arrival)
                write_rows(fixture.ledger, scale * BASE_ROWS)
                for compare in (False, True):
                    fixture.ranking(compare=compare)
                context = multiprocessing.get_context("fork")
                ledger_start = context.Barrier(writers + 3)
                barriers = (ledger_start, context.Barrier(writers), context.Barrier(writers))
                arguments = [(fixture, barriers, timeout, i, delay) for i, delay in enumerate(offsets)]
                arguments.extend((fixture, barriers, timeout, i, 0.) for i in (-1, -2))
                with processes(mixed_worker, arguments) as children:
                    deadline = monotonic() + timeout
                    ledger_start.wait(timeout)
                    results = [receive(channel, deadline) for _, channel in children]
                self.assert_writes(fixture, writers, scale, results)
                samples = defaultdict(list)
                for locks, scans, syncs in results[:writers]:
                    self.assertEqual(syncs, 0)
                    self.assertEqual(scans, {})
                    for lock, wait, hold in locks:
                        samples[lock].append((wait, hold))
                self.assertTrue({"ledger.jsonl.lock", "assets.yaml.lock", "fixture-0.md.items.lock"} <= samples.keys())
                report_metrics(tier, arrival, writers, scale, probe, timeout, samples)
                wall = perf_counter() - start
                print(f"concurrency {tier} {arrival}: {wall:.2f}s wall", flush=True)
                if wall > .35 * timeout:
                    print(f"warning: passing concurrency phase {tier}/{arrival} used {wall / timeout:.0%} "
                          "of its process timeout", flush=True)

    def assert_writes(self, fixture, writers, scale, results):
        expected_refs = {f"writer-{i}" for i in range(writers)}
        rows = []
        for segment in [*sorted(fixture.root.glob("ledger.jsonl.archive-*")), fixture.ledger]:
            with segment.open(encoding="utf-8") as ledger:
                rows.extend(json.loads(line) for line in ledger)
        self.assertEqual([entry["ref"] for entry in rows[:scale * BASE_ROWS]],
                         [f"seed-{i}" for i in range(scale * BASE_ROWS)])
        appended = rows[scale * BASE_ROWS:]
        version = orch._ledger.installed_skill_version()
        self.assertEqual({entry["skill_version"] for entry in appended}, {version})
        self.assertEqual(len({entry["idempotency_key"] for entry in appended}), len(appended))
        self.assertEqual(len({entry["host_id"] for entry in appended}), 1)
        recorded = [{k: v for k, v in entry.items() if k not in ("host_id", "idempotency_key")}
                    for entry in appended if entry["event"] == "select"]
        self.assertCountEqual(recorded, [dict(row(ref), skill_version=version) for ref in expected_refs | {"shared"}])
        self.assertEqual([entry["run_key"] for entry in appended if entry["event"] == "usage"], ["shared-usage"])
        self.assertEqual(len(rows), scale * BASE_ROWS + writers + 2)
        # The weekly writers share one plan, which must fit as a complete row.
        plans = fixture.board_plans("--limit", max(16_384, 512 * (writers + 1)))
        self.assertEqual(Counter(item["item"] for item in plans[0]["items"]),
                         Counter(["Seed item", *(f"Writer {i}" for i in range(writers))]))
        self.assertIn("Keep this paragraph.", fixture.plan.read_text(encoding="utf-8"))
        assets = orch.load_yaml(fixture.assets.read_text(encoding="utf-8"))
        self.assertEqual(Counter((provider["id"], provider["status"]) for provider in assets["providers"]),
                         Counter((f"fixture-{i}", "low") for i in range(writers)))
        for snapshots in results[writers:]:
            before_refs, after_refs = (snapshot[0] for snapshot in snapshots)
            self.assertEqual(after_refs[:len(before_refs)], before_refs)
            for refs, usage, version, prose_preserved in snapshots:
                self.assertEqual(len(refs), len(set(refs)))
                self.assertLessEqual(set(refs), expected_refs)
                self.assertLessEqual(set(usage), {"shared-usage", *(f"seed-{i}" for i in range(0, scale * BASE_ROWS, 32))})
                self.assertEqual(version, 1)
                self.assertTrue(prose_preserved)
        for compare in (False, True):
            cached = fixture.ranking(compare=compare)
            suffix = "compare" if compare else "selection"
            payload = json.loads(fixture.ledger.with_suffix(f".jsonl.{suffix}-cache.json").read_text(encoding="utf-8"))
            self.assertIsInstance(payload["active"], dict)
            with patch.dict(os.environ, {"AO_LEDGER_CACHE": "0"}):
                self.assertEqual(cached, fixture.ranking(compare=compare))
            self.assertEqual({entry["ref"] for _, entry in cached[0] if entry["ref"].startswith("writer-")}, expected_refs)

    def test_commands_read_the_repository_fleets(self):
        fixture = Fixture(self.root / "fleet")
        snapshot = fixture.root / "snapshot.json"
        snapshot.write_text('{"threads": []}', encoding="utf-8")
        for previous, count in zip((0, *FLEETS), FLEETS):
            with self.subTest(repositories=count):
                with fixture.ledger.open("a", encoding="utf-8") as ledger:
                    for index in range(previous, count):
                        slug = f"fixture-{index}"
                        plan = PLAN.replace("## Current state", f"- Repo: fixture/{slug}\n"
                                            f"- Owner thread: owner-{index}\n\n## Current state")
                        (fixture.plans / f"{slug}.md").write_text(
                            plan.replace("| pending |", "| in progress |"), encoding="utf-8")
                        ledger.write(json.dumps({**row(f"retro-{index}", slug), "event": "friction",
                                                 "severity": "P2", "category": "navigation"}) + "\n")
                self.assertEqual(Counter(plan["plan"] for plan in fixture.board_plans()),
                                 Counter(f"fixture-{i}" for i in range(count)))
                self.assertIn(f"conversations: {count} no-thread", fixture.cli("tick", "--snapshot", snapshot))
                self.assertIn("friction: 1 new row(s)", fixture.cli("retro-check", "--repo", f"fixture-{count - 1}"))
                with patch.dict(os.environ, {"AGENT_ORCHESTRATION_ASSETS": str(fixture.assets)}):
                    self.assertEqual(set(orch.release_notification_threads(fixture.root)),
                                     {f"owner-{i}" for i in range(count)})
