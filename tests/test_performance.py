"""Scaling regressions on synthetic inputs and deterministic guard decisions."""

import contextlib
from collections import Counter
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import statistics
import subprocess
import sys
import tempfile
from time import process_time
import tracemalloc
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "skills/agent-orchestration/scripts"))
import orch  # noqa: E402
from tests import _projected_load  # noqa: E402
from tests._isolation import isolate_module, run_cli  # noqa: E402
from tools import performance, repo, suite_weights  # noqa: E402

setUpModule = isolate_module


class PerformanceDelta(unittest.TestCase):
    def test_pr_latency_output_includes_signed_delta(self):
        lines = []
        failed = performance.compare({"faster": 8.0, "slower": 12.0},
                                     {"faster": 10.0, "slower": 10.0}, 25, 100, lines.append)
        self.assertFalse(failed)
        self.assertIn("delta -2.0 ms (-20.0%)", lines[0])
        self.assertIn("delta +2.0 ms (+20.0%)", lines[1])

    def test_release_delta_table_shows_both_medians(self):
        lines = list(performance.release_delta_rows({"select": 8.0}, {"select": 10.0}))
        self.assertEqual(lines[-1], "| `select` | 10.0 ms | 8.0 ms | -2.0 ms (-20.0%) |")


class ReleasePerformance(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        entry = self.root / performance.ENTRY
        entry.parent.mkdir(parents=True)
        (self.root / "tests/fixtures/golden/input").mkdir(parents=True)
        entry.write_text("10.0\n", encoding="utf-8")
        repo._git_repo(tmp.name)
        self.git("tag", "v1.0.0")
        self.git("remote", "add", "origin", ".")
        entry.write_text("8.0\n", encoding="utf-8")
        self.git("commit", "-qam", "Release candidate")
        self.candidate = self.git("rev-parse", "HEAD")
        self.git("tag", "v1.0.1")
        entry.write_text("12.0\n", encoding="utf-8")
        self.git("commit", "-qam", "Later work")
        self.state = {"problems": [], "notes": [], "version": "1.0.1", "steps": [], "plan": None}

    def git(self, *args):
        rc, out = repo.sh(["git", *repo.GIT_FIXTURE_CFG, *args], self.root)
        self.assertEqual(rc, 0, out)
        return out.strip()

    def dry_run(self, *args, timing=None):
        output = io.StringIO()
        with (patch.object(repo.repo_release, "release_state", return_value=self.state),
              patch.object(repo.repo_release, "load_repo_tool", return_value=performance),
              patch.object(performance, "commands", return_value={"--help": ["--help"]}),
              patch.object(performance, "measure_cli", side_effect=timing) as samples,
              contextlib.redirect_stdout(output)):
            rc = repo.main(["release", "--root", str(self.root), *args])
        self.assertEqual(rc, 0, output.getvalue())
        return output.getvalue().splitlines(), samples.call_count

    @staticmethod
    def timing(entry, *_args, **_kwargs):
        return float(entry.read_text(encoding="utf-8"))

    def test_planned_release_prints_measured_delta_at_default_sample_count(self):
        self.state["previous_release"] = ("v1.0.0", self.git("rev-parse", "v1.0.0"))
        lines, samples = self.dry_run(timing=self.timing)
        self.assertIn("| `--help` | 10.0 ms | 12.0 ms | +2.0 ms (+20.0%) |", lines)
        self.assertIn("Performance delta vs v1.0.0", lines)
        self.assertEqual(samples, 8)

    def test_committed_release_compares_candidate_to_tag_on_its_parent(self):
        self.state["candidate_commit"] = self.candidate
        lines, samples = self.dry_run("--perf-runs", "1", timing=self.timing)
        self.assertIn("| `--help` | 10.0 ms | 8.0 ms | -2.0 ms (-20.0%) |", lines)
        self.assertIn("Performance delta vs v1.0.0", lines)
        self.assertEqual(samples, 4)

    def test_release_reports_unavailable_performance_measurement(self):
        self.state["previous_release"] = ("v1.0.0", self.git("rev-parse", "v1.0.0"))
        lines, _ = self.dry_run("--perf-runs", "1", timing=ValueError("fixture measurement failed"))
        self.assertIn("Performance delta vs v1.0.0 (unavailable): fixture measurement failed", lines)

    def test_release_can_skip_performance_measurement(self):
        self.state["previous_release"] = ("v1.0.0", self.git("rev-parse", "v1.0.0"))
        with patch.object(performance, "measure_against") as measure:
            lines, _ = self.dry_run("--perf-runs", "0")
        measure.assert_not_called()
        self.assertFalse(any(line.startswith("Performance delta") for line in lines), lines)


class ProjectedLoad(unittest.TestCase):
    def test_fixture_is_deterministic_and_spans_the_projected_fleet(self):
        writers, _ = _projected_load.TIERS["nightly"]
        repositories = _projected_load.REPOS["nightly"]
        count = writers * repositories
        with tempfile.TemporaryDirectory() as tmp:
            left, right = (Path(tmp) / name for name in ("left", "right"))
            summary = _projected_load.build_fixture(left, "nightly", count)
            _projected_load.build_fixture(right, "nightly", count)
            self.assertEqual(left.read_bytes(), right.read_bytes())
            self.assertEqual(summary["bytes"], left.stat().st_size)
            rows = [json.loads(line) for line in left.read_text().splitlines()]
        self.assertEqual(len({row["repo"] for row in rows}), repositories)
        self.assertEqual(len({row["host_id"] for row in rows}), writers)
        self.assertEqual(len({row["ref"] for row in rows}), count)
        self.assertEqual({row["event"] for row in rows}, {"select", "usage"})

    def test_projection_does_not_scale_row_independent_append(self):
        observed = {"append": .002, "dedup": .4, "usage": .6}
        report = _projected_load.project(500_000, observed, "weekly")
        self.assertEqual(report["per_writer_s"], {"append": .002, "dedup": 16, "usage": 24})
        self.assertEqual(report["serial_burst_s"]["usage"], 24 * 128)


class Scaling(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.assets = self.root / "assets.yaml"
        self.parser = orch.build_parser()

    def command(self, handler, *argv):
        args = self.parser.parse_args([*map(str, argv), "--assets", str(self.assets), "--now", performance.NOW])

        def run():
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                rc = handler(args)
            self.assertEqual(rc, 0, output.getvalue())
            return output.getvalue()

        return run

    def assert_scales(self, small, large, memory_mib):
        def elapsed(run):
            times = []
            for _ in range(3):
                started = process_time()
                run()
                times.append(process_time() - started)
            return statistics.median(times)

        small()
        large()
        small_time, large_time = elapsed(small), elapsed(large)
        self.assertLess(large_time, 8 * small_time + 0.005, f"5x input: {small_time:.4f}s -> {large_time:.4f}s CPU")
        tracemalloc.start()
        try:
            large()
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertLess(peak, memory_mib * 1024**2, f"peak allocation: {peak / 1024**2:.1f} MiB")

    def test_ledger_history_scales_and_keeps_only_the_requested_ref(self):
        def history(rows):
            path = self.root / f"ledger-{rows}.jsonl"
            with path.open("w", encoding="utf-8") as stream:
                for ref in range(rows):
                    row = {"event": "complete", "ref": f"item-{ref}", "repo": "example",
                           "outcome": "ok", "model": "fixture-model", "details": "x" * 256}
                    stream.write(json.dumps(row) + "\n")
            run = self.command(orch.history_cmd, "history", "--ledger", path, "--ref", f"item-{rows - 1}")
            self.assertIn(f"item-{rows - 1}:", run())
            return run

        self.assert_scales(history(10_000), history(50_000), memory_mib=2)

    def test_context_quality_scales_with_many_turns_and_events_for_one_item(self):
        def history(count):
            path = self.root / f"context-{count}.jsonl"
            turn = {"event": "usage", "role": "orchestrator", "ref": "item",
                    "repo": "example", "observed_at": "2026-11-20T20:00:00Z",
                    "usage": {"context_input_tokens": {"value": 200}, "context_window": {"value": 1000}}}
            signal = {"event": "review-round", "repo": "example", "ref": "item", "result": "findings",
                      "ts": "2026-11-20T20:00:00Z"}
            path.write_text((json.dumps(turn) + "\n" + json.dumps(signal) + "\n") * count, encoding="utf-8")
            run = self.command(orch.history_cmd, "history", "--ledger", path, "--role", "orchestrator", "--context")
            self.assertIn(f"rework observed 0/0 derived {count}/{count}", run())
            return run

        self.assert_scales(history(2_000), history(10_000), memory_mib=32)

    def test_large_unrotated_selection_stays_within_peak_memory_budget(self):
        work = self.root / "active"
        performance.write_large_ledger(work, archived=False)
        run = self.command(orch.select, "select", "--ledger", work / "ledger.jsonl",
                           "--complexity", "standard", "--risk", "low", "--available", performance.AVAILABLE)
        for phase in ("cold", "after append"):
            with self.subTest(phase=phase):
                if phase == "after append":
                    performance.append_ledger_usage(work)
                tracemalloc.start()
                try:
                    output = run()
                    self.assertIn("dispatch ", output)
                    self.assertIn("note: calibration would", output)
                    _, peak = tracemalloc.get_traced_memory()
                finally:
                    tracemalloc.stop()
                self.assertLessEqual(peak, 25 * 1024**2, f"peak allocation: {peak / 1024**2:.1f} MiB")

    def test_comparison_reuses_large_active_summary_after_handback(self):
        work = self.root / "compare"
        performance.write_large_ledger(work, archived=False)
        ledger = work / "ledger.jsonl"
        run = self.command(orch.history_cmd, "history", "--compare", "gpt-6.2-sol@low,engine-other",
                           "--ledger", ledger)
        self.assertIn("gpt-6.2-sol@low: recorded 800; derived 0", run())
        offset = ledger.stat().st_size
        performance.append_ledger_usage(work)
        with ledger.open("a") as stream:
            stream.write(json.dumps({"event": "review-round", "repo": "example", "ref": "new-item",
                                     "ts": performance.NOW, "implementer": "engine-other", "result": "clean",
                                     "complexity": "standard"}) + "\n")
        history = orch._sibling_module("orch_selection_history")
        summarize = history._summarize
        offsets = []

        def observe(core, stream, summary, **kwargs):
            offsets.append(stream.tell())
            summarize(core, stream, summary, **kwargs)

        with patch.object(history, "_summarize", side_effect=observe):
            self.assertIn("engine-other: recorded 0; derived 1", run())
        self.assertEqual(offsets, [offset])

    def test_board_scales_to_fifty_plans_of_two_hundred_items(self):
        def board(count):
            path = self.root / str(count)
            path.mkdir()
            header = ("# Example\n\n## Current state\n\n### Items\n"
                      "| ID | Item | State | PR / issue | Needs owner |\n"
                      "|---|---|---|---|---|\n")
            for index in range(count):
                (path / f"plan-{index}.md").write_text(header + "".join(
                    f"| item-{i} | Example {i} | pending | | no |\n" for i in range(200)), encoding="utf-8")
            run = self.command(orch.board_cmd, "board", "--plans-dir", path, "--json", "--limit", "5000000")
            self.assertEqual(sum(len(plan["items"]) for plan in json.loads(run())["data"]["plans"]), count * 200)
            return run

        self.assert_scales(board(10), board(50), memory_mib=48)

    def test_tick_streams_unrelated_ledger_rows(self):
        snapshot = self.root / "worker.threads.json"
        shutil.copyfile(ROOT / "tests/fixtures/golden/input" / snapshot.name, snapshot)
        run = self.command(orch.tick_cmd, "tick", snapshot)
        ledger = self.root / "ledger.jsonl"
        review = {"repo": "workers", "event": "review-round", "ref": "PR-2", "run_id": "first"}
        first = json.dumps(dict(review, result="clean")) + "\n"
        second = json.dumps(dict(review, run_id="second", result="design-gap")) + "\n"
        ledger.write_text(first + second, encoding="utf-8")
        expected = run()
        self.assertIn("2 review rounds require redesign", expected)
        snapshot.with_name("worker.tick.json").unlink()
        # Updating the first round must not displace the second as the latest.
        ledger.write_text(first + second + performance.LEDGER_USAGE_ROW * 5000 + first, encoding="utf-8")
        tracemalloc.start()
        try:
            self.assertEqual(run(), expected)
            self.assertLess(tracemalloc.get_traced_memory()[1], 2 * 1024**2)
        finally:
            tracemalloc.stop()

    def test_tick_scales_to_a_five_hundred_thread_snapshot(self):
        def tick(count):
            path = self.root / f"tick-{count}.threads.json"
            threads = [{"id": f"worker-{i}", "ref": f"PR-{i}", "role": "implementer",
                        "state": "running", "progress_at": performance.NOW} for i in range(count)]
            path.write_text(json.dumps({"repo": "example", "updated_at": performance.NOW, "threads": threads}),
                            encoding="utf-8")
            run = self.command(orch.tick_cmd, "tick", path)
            self.assertEqual(len(orch._snapshot_data(orch._read_snapshot(path))["threads"]), count)

            def fresh_tick():
                path.with_name(f"tick-{count}.tick.json").unlink(missing_ok=True)
                run()

            return fresh_tick

        self.assert_scales(tick(100), tick(500), memory_mib=8)


class PerformanceGuard(unittest.TestCase):
    def test_run_suite_cleans_scratch_on_success_and_exception(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home, tmpdir = root / "home", root / "tmp"
            home.mkdir()
            tmpdir.mkdir()
            retained = tmpdir / "caller-owned"
            retained.touch()
            cleanup = tempfile.TemporaryDirectory.cleanup

            for error in (None, KeyboardInterrupt, RuntimeError):
                with self.subTest(error=error):
                    def run_profile(*_args, env, error=error, **_kwargs):
                        scratch = Path(env["TMPDIR"])
                        self.assertEqual(scratch.parent, tmpdir)
                        self.assertEqual(Path(env["HOME"]), home)
                        (scratch / "fixture").mkdir()
                        (scratch / "fixture" / "data").touch()
                        if error is not None:
                            raise error("profile interrupted")
                        return subprocess.CompletedProcess([], 0, stdout='{"count": 1}')

                    with (patch.dict(os.environ, HOME=str(home), TMPDIR=str(tmpdir)),
                          patch.object(tempfile, "tempdir", None),
                          patch.object(tempfile.TemporaryDirectory, "cleanup", autospec=True,
                                       side_effect=cleanup) as cleanup_spy,
                          patch.object(performance.subprocess, "run", side_effect=run_profile)):
                        if error is None:
                            self.assertEqual(performance.run_suite(ROOT, 1, 1), {"count": 1})
                        else:
                            with self.assertRaisesRegex(error, "profile interrupted"):
                                performance.run_suite(ROOT, 1, 1)
                        self.assertEqual(os.environ["TMPDIR"], str(tmpdir))
                        self.assertEqual(list(tmpdir.iterdir()), [retained])
                        cleanup_spy.assert_called_once()

    @unittest.skipUnless(shutil.which("git"), "land-check benchmark requires Git")
    def test_land_check_sample_has_a_resolvable_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            work, home = Path(tmp) / "work", Path(tmp) / "home"
            shutil.copytree(ROOT / "tests/fixtures/golden/input", work)
            env = {"HOME": str(home), "XDG_CONFIG_HOME": str(home), "GIT_CONFIG_NOSYSTEM": "1",
                   "PATH": performance.landing_fixture(work, home), "AGENT_ORCHESTRATION_ASSETS": str(work / "quota.yaml")}
            done = run_cli(ROOT / performance.ENTRY, *performance.commands()["land-check"], cwd=work, env=env,
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_tighter_of_absolute_and_relative_limits_wins(self):
        lines = []
        self.assertTrue(performance.compare({"relative": 121, "absolute": 151, "boundary": 120},
                                            {"relative": 100, "absolute": 140, "boundary": 100},
                                            20, 150, lines.append))
        self.assertEqual([line.rsplit(" ", 1)[-1] for line in lines], ["FAIL", "FAIL", "ok"])
        self.assertFalse(performance.compare({"select": 121}, {"select": 100}, 25, 200, lambda _: None))

    def test_large_ledger_has_its_own_absolute_budget(self):
        for name in performance.LEDGER_SELECT_COMMANDS:
            with self.subTest(name=name):
                baseline = {name: 3800}
                self.assertFalse(performance.compare({name: 300}, baseline, 20, 150, lambda _: None))
                self.assertTrue(performance.compare({name: 301}, baseline, 20, 150, lambda _: None))

    def test_noise_floor_allows_jitter_but_keeps_absolute_budget(self):
        measured = {"jitter": 38, "regression": 43, "crosses": 151}
        baseline = {"jitter": 32, "regression": 32, "crosses": 140}
        lines = []
        self.assertTrue(performance.compare(measured, baseline, 20, 150, lines.append, noise=10))
        self.assertEqual([line.rsplit(" ", 1)[-1] for line in lines], ["ok", "FAIL", "FAIL"])

    def test_base_at_the_budget_fails_only_on_a_regression_beyond_noise(self):
        lines = []
        self.assertFalse(performance.compare({"land-check": 151.6}, {"land-check": 149.0}, 20, 150, lines.append,
                                             noise=10))
        self.assertTrue(lines[0].endswith(" ok"))
        self.assertIn("advisory: land-check is over its 150 ms budget", lines[1])
        self.assertTrue(performance.compare({"land-check": 159.1}, {"land-check": 149.0}, 20, 150, lambda _: None,
                                            noise=10))
        self.assertFalse(performance.compare({"land-check": 149.0}, {"land-check": 150.9}, 20, 150, lambda _: None,
                                             noise=10))

    def test_budget_relief_boundaries(self):
        def passes(value, reference, noise=10):
            return not performance.compare({"cmd": value}, {"cmd": reference}, 20, 150, lambda _: None, noise=noise)

        self.assertFalse(passes(150.1, 140))  # base exactly budget - noise: no relief
        self.assertTrue(passes(150.1, 140.1))  # just inside the band
        self.assertTrue(passes(170, 160))  # base exactly budget + noise: relief up to base + noise
        self.assertFalse(passes(150.1, 160.1))  # just outside the band: the bare budget applies
        self.assertFalse(passes(150.1, 150, noise=0))  # zero noise keeps the bare budget

    def test_measure_alternates_the_pair_and_discards_warmups(self):
        head, base = ROOT / "candidate", ROOT / "base"
        samples = iter([500, 600, 30, 50, 58, 36])
        order = []

        def sample(entry, inputs, name, argv):
            self.assertEqual(inputs, head / "tests/fixtures/golden/input")
            self.assertEqual((name, argv), ("select", ["select"]))
            order.append(entry.relative_to(ROOT).parts[0])
            return next(samples)

        with patch.object(performance, "commands", return_value={"select": ["select"]}):
            medians = performance.measure(head, 2, base, sample=sample)
        self.assertEqual(order, ["base", "candidate", "candidate", "base", "base", "candidate"])
        self.assertEqual(medians, ({"select": 33}, {"select": 54}))

    def test_unavailable_default_ref_uses_committed_baseline(self):
        args = repo.build_parser().parse_args(["perf", "--root", str(ROOT)])
        measured = {name: 35.0 for name in performance.commands()}
        lines = []
        with patch.object(performance, "resolve_base", return_value=None):
            self.assertEqual(performance.run(args, lines.append, benchmark=lambda *_: (measured, None)), 0)
        self.assertEqual(len(lines), len(measured) + 1)
        self.assertTrue(lines[-1].endswith("(baseline file)"))

    def test_suite_reports_wait_without_failing_the_cpu_budget(self):
        result = {
            "count": 2, "cpu": 1.0, "metric": "suite CPU", "test_cpu": 1.0,
            "slow_wall": [(3.0, 0.1, "test_waiting")],
            "slow_cpu": [(0.9, 0.9, "test_computing")],
        }
        with patch.object(performance, "perf_counter", side_effect=[1.0, 5.0]):
            lines = []
            self.assertEqual(performance.report_suite(ROOT, 3.0, lines.append, lambda _: result), 0)
        self.assertIn("3.00 s wall minus CPU", lines[0])
        self.assertIn("test_waiting", lines[2])
        self.assertIn("wait does not fail", lines[-1])

        with patch.object(performance, "perf_counter", side_effect=[1.0, 5.0]):
            lines = []
            self.assertEqual(performance.report_suite(ROOT, 1.0, lines.append, lambda _: result), 1)
        self.assertIn("CPU budget exceeded", lines[-1])
        self.assertIn("test_computing", lines[-1])
        self.assertNotIn("test_waiting", lines[-1])

    @unittest.skipIf(performance.getrusage is None, "requires child CPU accounting")
    def test_suite_measures_child_cpu_and_ranks_cpu_separately_from_wall(self):
        class Profile(unittest.TestCase):
            @classmethod
            def setUpClass(cls):
                started = process_time()
                while process_time() - started < 0.1:
                    pass

            def test_burner(self):
                subprocess.run([sys.executable, "-c", "import time\n"
                                "started = time.process_time()\n"
                                "while time.process_time() - started < 0.2: pass"], check=True)

            def test_idle(self):
                pass

        suite = unittest.defaultTestLoader.loadTestsFromTestCase(Profile)
        output = io.StringIO()
        with (patch.object(unittest.defaultTestLoader, "discover", return_value=suite),
              patch.object(performance, "perf_counter", side_effect=(0, 1, 1, 3)),
              contextlib.redirect_stdout(output)):
            self.assertEqual(performance.profile_suite(1, 1), 0)
        result = json.loads(output.getvalue())
        prefix = Profile.test_burner.__qualname__.rsplit(".", 1)[0]

        self.assertGreaterEqual(result["cpu"], 0.28)
        _, child_cpu, name = result["slow_cpu"][0]
        self.assertGreaterEqual(child_cpu, 0.18)
        self.assertEqual(name, f"{__name__}.{prefix}.test_burner")
        self.assertEqual(result["slow_wall"][0][2], f"{__name__}.{prefix}.test_idle")
        self.assertGreaterEqual(result["fixtures"][0][0], 0.09)
        self.assertEqual(result["fixtures"][0][1], f"class setup {__name__}.{prefix}")

    def test_suite_attributes_a_setup_dominated_cpu_overrun(self):
        result = {
            "count": 1, "cpu": 6.0, "metric": "suite CPU", "test_cpu": 1.0,
            "slow_cpu": [(1.0, 1.0, "test_fast")],
            "fixtures": [(4.0, "class setup example.Fixture")],
        }
        lines = []
        self.assertEqual(performance.report_suite(ROOT, 5, lines.append, lambda _: result), 1)
        self.assertIn("1.00 s in tests, 5.00 s outside tests", lines[1])
        self.assertIn("class setup example.Fixture", lines[-1])
        self.assertNotIn("test_fast", lines[-1])

    def test_suite_fallback_names_setup_and_keeps_exact_rerun(self):
        label = "class setup example." + "Fixture" * 50
        result = {
            "count": 1, "cpu": 6.0, "metric": "suite CPU", "test_cpu": 1.0,
            "slow_cpu": [(1.0, 1.0, "test_fast")],
            "fixtures": [(4.0, label)],
        }
        args = repo.build_parser().parse_args(
            ["perf", "--suite", "--shard", "2/3", "--suite-seconds", "4.123456789", "--root", "/repo path"]
        )
        lines = []
        self.assertEqual(performance.run(args, lines.append, suite=lambda _: result), 1)
        self.assertIn(f"setup: {label}", lines[-2])
        self.assertTrue(lines[-1].endswith(
            "python3 tools/repo.py perf --suite --shard 2/3 --suite-seconds 4.123456789 --missing-weight-warning 20 --root '/repo path'"
        ))
        self.assertLessEqual(len(lines[-1]), 350)

    def test_suite_error_reruns_the_failed_shard_with_full_output(self):
        args = repo.build_parser().parse_args(["perf", "--suite", "--shard", "2/3", "--root", "/repo path"])
        lines = []
        with patch.object(performance.subprocess, "run", return_value=subprocess.CompletedProcess([], 1)):
            self.assertEqual(performance.run(args, lines.append), 1)
        self.assertIn("error: perf: unit tests failed", lines)
        self.assertTrue(lines[-1].endswith(
            "python3 tools/repo.py perf --suite --shard 2/3 --suite-seconds 60 --missing-weight-warning 20 --full --root '/repo path'"
        ))

    def test_benchmark_error_and_regression_use_the_selected_inputs(self):
        args = repo.build_parser().parse_args(
            ["perf", "--root", "/repo path", "--baseline", "my baseline.json", "--runs", "3"]
        )
        for fails in (True, False):
            with self.subTest(invalid=fails):
                lines = []
                with patch.object(performance, "load_baseline", side_effect=ValueError("invalid baseline") if fails else None), patch.object(
                    performance, "compare", return_value=True
                ):
                    self.assertEqual(performance.run(args, lines.append, benchmark=lambda *_: ({}, None)), 1)
                self.assertIn(" and rerun python3 tools/repo.py perf --runs 3", lines[-1])
                self.assertTrue(lines[-1].endswith("'--baseline=my baseline.json' --root '/repo path'"))

    def test_suite_failure_action_fits_the_output_contract(self):
        slowest = [
            (1.0, 1.0, f"test_repository_performance.Suite.test_{scenario}_under_cpu_budget")
            for scenario in ("discovery", "fixtures", "subprocesses", "imports", "reporting")
        ]
        result = {
            "count": len(slowest), "cpu": 6.0, "metric": "suite CPU", "test_cpu": 5.0,
            "slow_cpu": slowest,
        }
        lines = []
        self.assertEqual(performance.report_suite(ROOT, 1, lines.append, lambda _: result), 1)
        self.assertTrue(lines[-1].startswith("action: "))
        self.assertLessEqual(len(lines[-1]), 350)
        self.assertIn(slowest[0][2], lines[-1])
        for _, _, name in slowest:
            self.assertTrue(any(line.startswith("slow: ") and line.endswith(name) for line in lines))

    def test_suite_attributes_distributed_setup_cpu_to_overhead(self):
        result = {
            "count": 1, "cpu": 6.0, "metric": "suite CPU", "test_cpu": 1.0,
            "slow_cpu": [(1.0, 1.0, "test_fast")],
            "fixtures": [(2.0, "class setup example.First"), (1.5, "class setup example.Second")],
        }
        lines = []
        self.assertEqual(performance.report_suite(ROOT, 5, lines.append, lambda _: result), 1)
        self.assertIn("suite discovery, fixtures, and runner overhead", lines[-1])

    def test_suite_uses_a_wall_budget_without_child_cpu_accounting(self):
        with patch.object(performance, "getrusage", None), patch.object(performance, "process_time", return_value=1.0):
            self.assertEqual(performance.suite_cpu(), 1.0)
        result = {
            "count": 1, "cpu": 1.0, "metric": "parent CPU", "test_cpu": 1.0,
            "slow_wall": [(3.0, 1.0, "test_subprocess")],
        }
        lines = []
        with patch.object(performance, "perf_counter", side_effect=[1.0, 5.0]):
            self.assertEqual(performance.report_suite(ROOT, 3, lines.append, lambda _: result), 1)
        self.assertIn("wall budget exceeded (child CPU unavailable)", lines[-1])
        self.assertIn("test_subprocess", lines[-1])

    def test_real_discovery_is_partitioned_once_by_the_ci_matrix(self):
        matrix = run_cli(ROOT / "tools/repo.py", "unit-shards", "--all", cwd=ROOT,
                         capture_output=True, text=True, check=True)
        shards = json.loads(matrix.stdout)
        self.assertTrue(shards)
        self.assertEqual(shards, [f"{index}/{len(shards)}" for index in range(1, len(shards) + 1)])
        suite = unittest.defaultTestLoader.discover(str(ROOT / "tests"))
        discovered = [case.id() for case in performance.test_cases(suite)]
        self.assertTrue(discovered)
        self.assertEqual(len(discovered), len(set(discovered)), "discovery returned duplicate test IDs")
        partitioned = [case.id() for spec in shards
                       for case in performance.suite_shard(suite, *performance.shard_spec(spec))]
        self.assertEqual(Counter(partitioned), Counter(discovered))

    def test_unweighted_report_and_configurable_warning(self):
        result = {"count": 1, "discovered": 100, "missing_weights": 21, "cpu": 1.0,
                  "metric": "suite CPU", "test_cpu": 1.0, "slow_wall": []}
        for threshold, warning in ((20, True), (21, False)):
            args = repo.build_parser().parse_args(["perf", "--suite", "--missing-weight-warning", str(threshold)])
            lines = []
            self.assertEqual(performance.run(args, lines.append, suite=lambda _: result), 0)
            self.assertIn("weights: 21 of 100 discovered tests have no recorded weight", lines)
            hint = "python3 -I tools/performance.py --record-weights-from-ci <run-id of a green full validate run for this commit>"
            self.assertEqual(any(hint in line and "after a full validate run" in line for line in lines), warning)
        args = repo.build_parser().parse_args(["perf", "--suite", "--missing-weight-warning", "-1"])
        lines = []
        self.assertEqual(performance.run(args, lines.append, suite=lambda _: result), 1)
        self.assertIn("error: perf: --missing-weight-warning must be nonnegative", lines)

    def test_partition_weights_reads_weights_and_tolerates_unreadable_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            weights = Path(tmp) / "suite-weights.json"
            self.assertEqual(suite_weights.partition_weights(weights), {})
            weights.write_text("<<<<<<< ours\n{}\n=======\n", encoding="utf-8")
            self.assertEqual(suite_weights.partition_weights(weights), {})
            recorded = {"a": 1.0, "stale": 2.0}
            weights.write_text(json.dumps(recorded), encoding="utf-8")
            self.assertEqual(suite_weights.partition_weights(weights), recorded)

    def test_weighted_assignments_balance_and_break_ties_deterministically(self):
        weights = {"heavy": 9.0, "other": 8.0, "medium": 2.0, "light": 1.0}
        assigned, _ = suite_weights.partition(suite_weights.estimates(weights), 2)
        reversed_weights = dict(reversed(list(weights.items())))
        self.assertEqual(assigned, suite_weights.partition(suite_weights.estimates(reversed_weights), 2)[0])
        loads = [sum(weight for name, weight in weights.items() if assigned[name] == index) for index in range(2)]
        self.assertEqual(loads, [10.0, 10.0])

    def test_twelve_unweighted_tests_raise_peak_by_at_most_one_estimate(self):
        count = 12
        weights = {f"test_{module}.Example.test_recorded_{index:02}": weight
                   for module, weight in (("fast", 2.0), ("slow", 4.0)) for index in range(count)}
        estimates = {f"{prefix}_{index:02}": weight for prefix, weight in (
            ("test_fast.Example.test_new", 2.0),
            ("test_new_module.Example.test_new", 3.0),
            ("test_repo_output_contract.RepoContract.test_behaviour_case_new", 4.0),
        ) for index in range(4)}

        def loads(predicted_weights):
            cases = [unittest.FunctionTestCase(lambda: None) for _ in predicted_weights]
            for case, name in zip(cases, predicted_weights):
                case.id = lambda name=name: name
            suite = unittest.TestSuite(cases)
            return [sum(predicted_weights[case.id()]
                        for case in performance.suite_shard(suite, index, count, weights=weights))
                    for index in range(1, count + 1)]

        baseline = loads(weights)
        self.assertEqual(baseline, [6.0] * count)
        expanded = loads(weights | estimates)
        self.assertLessEqual(max(expanded) - max(baseline), max(estimates.values()))
        self.assertEqual(sum(expanded) - sum(baseline), sum(estimates.values()))

    def test_record_weights_only_replaces_file_for_a_passing_suite(self):
        class Example(unittest.TestCase):
            def test_ok(self):
                pass

            def test_failure(self):
                self.fail("expected failure")

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "weights.json"
            path.write_text("original", encoding="utf-8")
            for name, expected in (("test_failure", 1), ("test_ok", 0)):
                suite = unittest.TestSuite([Example(name)])
                with (patch.object(unittest.defaultTestLoader, "discover", return_value=suite),
                      patch.object(unittest.case, "_module_cleanups", []),
                      contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO())):
                    self.assertEqual(performance.profile_suite(1, 1, path), expected)
                if expected:
                    self.assertEqual(path.read_text(encoding="utf-8"), "original")
                else:
                    weights = json.loads(path.read_text(encoding="utf-8"))
                    self.assertEqual(list(weights), [Example(name).id()])
                    self.assertGreaterEqual(weights[Example(name).id()], 0)

    def test_suite_shards_partition_discovery_by_test_id(self):
        def make_case(number):
            def run_case():
                pass

            run_case.__name__ = f"example_{number}"
            return unittest.FunctionTestCase(run_case)

        cases = [make_case(number) for number in range(11)]
        suite = unittest.TestSuite([unittest.TestSuite(cases[:5]), unittest.TestSuite(cases[5:])])
        self.assertEqual(performance.shard_spec("2/3"), (2, 3))
        for invalid in ("0/3", "4/3", "1/0", "2", "1/two"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                performance.shard_spec(invalid)
        shards = [list(performance.suite_shard(suite, index, 3)) for index in range(1, 4)]
        self.assertCountEqual([case for shard in shards for case in shard], cases)
        self.assertTrue(all(shards))

        reordered = unittest.TestSuite(reversed(cases))
        for index, shard in enumerate(shards, start=1):
            self.assertEqual(list(performance.suite_shard(reordered, index, 3)), list(reversed(shard)))

    def test_check_pr_prints_net_line_growth_and_warns_softly(self):
        with tempfile.TemporaryDirectory() as tmp:
            body = Path(tmp) / "body.md"
            body.write_text("## Generality\nAll users\n## Configurability\nDefaults\n## Determinism\nGit diff\n## Verification\nOffline checks passed.\n## Not verified\nNo gaps.\n")
            diff = ("30\t100\tskills/agent-orchestration/scripts/orch.py\0"
                    "78\t0\tskills/agent-orchestration/scripts/orch_core.py\0"
                    "300\t0\tskills/agent-orchestration/scripts/commands/future.py\0"
                    "20\t0\tskills/agent-orchestration/SKILL.md")
            lines = []
            with (
                patch.object(repo.repo_pr, "check_base", return_value=False),
                patch.object(repo.repo_pr, "pr_happy_path_errors", return_value=[]),
            ):
                self.assertEqual(repo.cmd_check_pr(tmp, "main", body, out=lines.append, run=lambda *_: (0, diff),
                                                  orch_line_warning=7), 0)
            self.assertTrue(lines[0].startswith("scripts line delta (all Python modules): +308 (warning:"))
            self.assertTrue(lines[-1].startswith("ok:"))


class InstalledCache(unittest.TestCase):
    def test_core_loads_by_path_without_registration(self):
        core_path = (ROOT / performance.ENTRY).with_name("orch_core.py")
        spec = importlib.util.spec_from_file_location("unregistered_orch_core", core_path)
        core = importlib.util.module_from_spec(spec)
        self.assertNotIn(spec.name, sys.modules)
        spec.loader.exec_module(core)
        with tempfile.TemporaryDirectory() as tmp:
            assets = Path(tmp) / "assets.yaml"
            with patch.object(core, "def_assets", return_value=str(assets)):
                self.assertEqual(core.def_ledger(), str(assets.with_name("ledger.jsonl")))

    def test_entry_keeps_bytecode_out_of_project_git_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp)
            scripts = project / ".agents/skills/agent-orchestration/scripts"
            scripts.mkdir(parents=True)
            for source in (ROOT / performance.ENTRY).parent.glob("*.py"):
                shutil.copyfile(source, scripts / source.name)

            def git(*args):
                return subprocess.run(["git", *args], cwd=project, check=True, capture_output=True, text=True).stdout

            git("init", "--quiet", "--template=")
            git("add", ".agents")
            before = git("status", "--short", "--untracked-files=all")
            output = run_cli(scripts / "orch.py", "--help", cwd=project, check=True, capture_output=True, text=True)
            self.assertTrue(output.stdout.startswith("usage: orch.py"))
            ignore = scripts / "__pycache__/.gitignore"
            self.assertTrue(list(ignore.parent.glob("orch_cli.*.pyc")))
            self.assertFalse(list(ignore.parent.glob("orch_core.*.pyc")))
            run_cli(scripts / "orch.py", "hook", "probe", cwd=project, check=True, input="{}", text=True)
            self.assertEqual(git("status", "--short", "--untracked-files=all"), before)
            run_cli(scripts / "orch.py", "severity", cwd=project, check=True, capture_output=True)
            self.assertTrue(list(ignore.parent.glob("orch_core.*.pyc")))
            self.assertEqual(ignore.read_text(encoding="utf-8"), "*\n")
            self.assertEqual(git("status", "--short", "--untracked-files=all"), before)
            ignore.write_text("# Local cache policy\n*\n", encoding="utf-8")
            run_cli(scripts / "orch.py", "--help", cwd=project, check=True, capture_output=True)
            self.assertEqual(ignore.read_text(encoding="utf-8"), "# Local cache policy\n*\n")
