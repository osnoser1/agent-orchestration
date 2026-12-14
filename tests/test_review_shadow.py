"""Internal routing, storage parity and review isolation."""

from contextlib import redirect_stderr
import io
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
from uuid import UUID
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from tests._isolation import isolate_module, run_orch
from tests._orch_test_support import ORCH, orch
from tests.test_land_receipts import ReceiptFixture
from tests import test_merge_update_226
from tools import performance

setUpModule = isolate_module
QUERY = ["_review_summary"]


class Shadow(TestCase):
    def setUp(self):
        self.ledger = Path.home() / "reviews.jsonl"
        self.policy = SimpleNamespace(ledger_path=self.ledger, repo="app", aliases={"old": "app"},
                                      trusted_names={"app", "trusted"}, ref="PR-7")
        self.dispatcher = orch.command_dispatcher()
        self.row = dict(event="review-round", repo="app", ref="PR-7", run_id="r", result="findings")
        self.write(self.row)

    def write(self, *rows):
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rows))

    def query(self, mode="python", assets=None, **kwargs):
        with patch.dict(os.environ, AO_ENGINE=mode, AO_NATIVE=""):
            return self.dispatcher._shadow(QUERY, assets or {}, self.policy, **kwargs)

    def test_private_route_and_rollback(self):
        with patch.object(orch._check_module, "source_available") as probe:
            for cmd in ("hook", "select", "land-check", "review-round", "history", "log"):
                self.assertIsNone(self.dispatcher._shadow([cmd], None, None))
            for pin, override in (("python", "hybrid"), ("ts", "python"), ("python", "")):
                self.assertEqual(self.query(override, {"preferences": {"runtime": {"engine": pin}}})["findings"], 1)
            probe.assert_not_called()
        for method in ("query", "mutate", QUERY[0]):
            reply = self.dispatcher.dispatch(dict(jsonrpc="2.0", method=method, id=1, params={"command": QUERY[0]}))
            self.assertIn("error", reply)

    def test_missing_and_invalid_runtime_warn_once(self):
        for mode, hint in (("hybrid", "worktree-setup.sh"), ("unknown", "unset AO_ENGINE")):
            errors = io.StringIO()
            with redirect_stderr(errors), patch.object(orch._check_module, "source_available", return_value=False):
                self.assertEqual(self.query(mode)["findings"], 1)
            self.assertEqual(errors.getvalue().count("note:"), 1)
            self.assertIn(hint, errors.getvalue())

    def test_native_preference_and_no_retry(self):
        adapter = orch._sibling_module("orch_review_shadow")
        with patch.dict(os.environ, AO_ENGINE="ts", AO_NATIVE="1"), patch.object(
                orch._check_module, "source_available", return_value=True):
            self.assertEqual(adapter.entry(orch, {}, "verified"), ["verified"])
            self.assertNotEqual(adapter.entry(orch, {"preferences": {"runtime": {"native": False}}}, "verified"), ["verified"])
            with patch.dict(os.environ, AO_NATIVE="0"):
                self.assertNotEqual(adapter.entry(orch, {}, "verified"), ["verified"])
        with patch.object(subprocess, "Popen", side_effect=OSError("failed")) as spawn, self.assertRaises(OSError):
            self.query("hybrid", native_entry="verified")
        self.assertEqual(spawn.call_count, 1)

    def test_actual_shapes_and_one_child(self):
        base = dict(self.row, base="a"*40, head="b"*40, old_base="c"*40, old_head="d"*40, dirty=False)
        self.write(dict(base, scope="range-diff", repo="old"),
                   dict(base, scope="merge-resolution", repo="trusted", run_id="s", resolves=["r"]),
                   dict(self.row, result="clean"), dict(self.row, event="self-review"),
                   dict(self.row, event="usage"), dict(self.row, run_id="t", repo="other"),
                   dict(self.row, run_id="u", ref="PR 7"), dict(self.row, run_id="v", ref="PR-8"))
        expected = {"findings": 1, "clean": 1, "regression": 0, "design-gap": 0}
        self.assertEqual(self.query(), expected)
        self.assertEqual(self.query(legacy=True), dict(expected, findings=2))
        adapter = orch._sibling_module("orch_review_shadow")
        self.assertEqual([e["run_id"] for e in adapter.records(orch, self.policy, False)], ["r", "s"])
        if orch._check_module.source_available():
            before = self.ledger.read_bytes()
            with patch.object(subprocess, "Popen", wraps=subprocess.Popen) as spawn:
                self.assertEqual(self.query("hybrid"), expected)
            self.assertEqual(spawn.call_count, 1)
            self.assertEqual(Path(spawn.call_args.args[0][0]).name, "node")
            self.assertEqual(self.ledger.read_bytes(), before)

    def test_log_then_summary_reads_committed_state_and_excludes_attempts(self):
        request = {"jsonrpc": "2.0", "id": 1, "method": "mutate", "params": {"command": "log", "argv": [
            "--ledger", str(self.ledger), "--ref", "PR-7", "--complexity", "standard", "--risk", "low",
            "--provider", "codex", "--model", "gpt-6.2-sol", "--effort", "low"]}}
        reply = self.dispatcher.dispatch(request)
        self.assertEqual(reply["result"]["status"], 0, reply)
        backend = orch._ledger.backend(self.ledger)
        seen = []

        def observe(**kwargs):
            for pos, row in backend.iter_entries(**kwargs):
                seen.append(row["event"])
                yield pos, row

        with patch.object(orch._ledger, "backend", return_value=SimpleNamespace(iter_entries=observe)):
            self.assertEqual(self.query("hybrid")["findings"], 1)
        self.assertEqual(seen, ["review-round", "select"])

    def test_invalid_or_incomplete(self):
        for bad in (None, dict(self.row, resolves=1), dict(self.row, scope="range-diff"),
                    dict(self.row, run_id=""), dict(self.row, result="approved")):
            self.write(self.row, bad)
            with self.assertRaises(ValueError):
                self.query()
        self.write({k: v for k, v in self.row.items() if k != "result"})
        self.assertEqual(sum(self.query().values()), 0)
        for output in ("{}", '{"clean":true}', '{"clean":1,"findings":0,"regression":0,"design-gap":0}'):
            with patch.object(subprocess, "Popen") as spawn, self.assertRaises(ValueError):
                child = spawn.return_value.__enter__.return_value
                child.stdout.read.return_value = output
                child.wait.return_value = 0
                self.query("hybrid", native_entry=sys.executable)

    def test_child_exit_and_cancellation_never_retry(self):
        for status in (7, -signal.SIGTERM):
            with patch.object(subprocess, "Popen") as spawn, self.assertRaises(subprocess.CalledProcessError) as failed:
                child = spawn.return_value.__enter__.return_value
                child.wait.return_value = status
                child.stdout.read.return_value = b""
                self.query("hybrid", native_entry=sys.executable)
            spawn.assert_called_once()
            self.assertEqual(failed.exception.returncode, 7 if status == 7 else 143)
        for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            previous = signal.getsignal(number)
            with patch.object(subprocess, "Popen") as spawn, self.assertRaises(SystemExit) as cancelled:
                child = spawn.return_value.__enter__.return_value
                child.stdin.write.side_effect = lambda _, sig=number: signal.raise_signal(sig)
                self.query("hybrid", native_entry=sys.executable)
            self.assertEqual(cancelled.exception.code, 128 + number)
            child.send_signal.assert_called_once_with(number)
            self.assertIs(signal.getsignal(number), previous)

    def test_producer_stops_before_end_marker(self):
        for bad in (dict(self.row, run_id="x"*16384), dict(self.row, result="unknown")):
            self.write(bad)
            with patch.object(subprocess, "Popen") as spawn, self.assertRaises(ValueError):
                child = spawn.return_value.__enter__.return_value
                child.poll.return_value = None
                self.query("hybrid", native_entry=sys.executable)
            child.stdin.write.assert_not_called()
            child.kill.assert_called_once()

    def test_early_exit_reports_status_on_write_or_close(self):
        adapter = orch._sibling_module("orch_review_shadow")
        for status, size in ((7, 1), (-signal.SIGTERM, 16000)):
            with self.subTest(status=status), subprocess.Popen(
                [sys.executable, "-I", "-c", "import signal; signal.pause()"] if status < 0
                else [sys.executable, "-I", "-c", "raise SystemExit(7)"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=1024,
            ) as child:
                if status < 0:
                    child.terminate()
                self.assertEqual(child.wait(timeout=5), status)
                with self.assertRaises(subprocess.CalledProcessError) as failed:
                    adapter.run_child(child, [{"run_id": "r" * size}])
                self.assertEqual(failed.exception.returncode, 7 if status == 7 else 143)
                self.assertTrue(child.stdin.closed)

    def test_buffered_teardown_preserves_producer_error_or_cancellation(self):
        adapter = orch._sibling_module("orch_review_shadow")

        def interrupted(error):
            yield self.row
            raise error

        for error in (ValueError("malformed record"), SystemExit(143)):
            with self.subTest(error=error):
                with self.assertRaises(type(error)) as raised, subprocess.Popen(
                    [sys.executable, "-I", "-c", "pass"], stdin=subprocess.PIPE, stdout=subprocess.PIPE
                ) as child:
                    child.wait(timeout=5)
                    adapter.run_child(child, interrupted(error))
                self.assertIs(raised.exception, error)

    def test_paired_margin_and_interleaving(self):
        for delay, fails in ((2, False), (2.01, True)):
            calls = []

            def sample(*args, engine, calls=calls, delay=delay):
                calls.append(engine)
                return 10 + (delay if engine == "hybrid" else 0)

            self.assertEqual(performance.paired(Path.home(), 2, 2, lambda _: None, sample), fails)
            self.assertEqual(calls, ["python", "hybrid", "hybrid", "python", "python", "hybrid"] * 4)


class ShadowIsolation(ReceiptFixture, TestCase):
    def test_poison_cannot_change_review_or_merge_decisions(self):
        self.scope()
        self.review("first", "pool-b", "engine-b")
        test_merge_update_226.MergeUpdate.merge_update(self, False, evil=True, scope=False)
        before = self.ledger.read_bytes()
        results = []
        with patch.object(orch, "command_dispatcher", return_value=orch.command_dispatcher()) as factory:
            for mode in ("python", "hybrid"):
                self.ledger.write_bytes(before)
                Path(str(self.ledger) + ".gates.json").unlink(missing_ok=True)
                env = dict(self.env, AO_ENGINE=mode)
                args = ["--ref", self.ref, *self.range, "--catalog", str(self.catalog), "--now", performance.NOW]
                commands = [["land-check", "--repo", str(self.checkout), "--risk", "low"],
                            ["review-round", "--repo-dir", str(self.checkout), "--cap"],
                            ["review-round", "--repo-dir", str(self.checkout), "--run-id", "second",
                             "--result", "findings", "--reviewer", "pool-b:engine-b@high", "--implementer", "engine-a",
                             "--evidence", "checks:green"]]
                with (patch.object(factory.return_value, "_shadow", return_value={"clean": 99} if mode == "hybrid" else None),
                      patch("uuid.uuid4", side_effect=[UUID(int=n) for n in range(1, 20)])):
                    outcomes = [run_orch(orch, ORCH, cmd + args, self.root, env) for cmd in commands]
                    results.append((outcomes, self.ledger.read_bytes()))
        self.assertEqual([status for status, _ in results[0][0]], [3, 3, 0])
        self.assertIn("--merge-from", results[0][0][0][1])
        self.assertEqual(results[0], results[1])


class ReadOnlyLedger(TestCase):
    def test_sandboxed_subscriber(self):
        from tests._engine_sandbox import sandbox_program
        from tests.test_engine_oracle import sandbox_works

        program = sandbox_program()
        if not program or not sandbox_works() or not orch._check_module.source_available():
            if sys.platform == "linux" and os.environ.get("AO_REQUIRE_ENGINE_SANDBOX") == "1":
                self.fail("run scripts/worktree-setup.sh, install bubblewrap and enable user namespaces")
            self.skipTest("requires the prepared checkout and engine sandbox")
        native = None
        if binary := os.environ.get("ORCH_BIN"):
            native = shutil.which(binary)
            self.assertIsNotNone(native, f"ORCH_BIN is not executable: {binary}")
        root = Path.home()
        ledger = root / "ledger.jsonl"
        data = b'{"event":"review-round","run_id":"r","ref":"R","repo":"app","result":"clean"}\n'
        ledger.write_bytes(data)
        policy = SimpleNamespace(ledger_path=ledger, repo="app", aliases={}, trusted_names={"app"}, ref="R")
        sandbox = ([program, "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--"]
                   if sys.platform == "linux" else [program, "-p", "(version 1)(allow default)(deny file-write*)"])
        spawn = subprocess.Popen

        def sandboxed(command, **kwargs):
            return spawn([*sandbox, *command], **kwargs)

        for mode in (("0", "1") if native else ("0",)):
            with (self.subTest(native=mode), patch.dict(os.environ, AO_ENGINE="hybrid", AO_NATIVE=mode),
                  patch.object(subprocess, "Popen", side_effect=sandboxed) as child):
                result = orch.command_dispatcher()._shadow(QUERY, {}, policy, native_entry=native)
                child.assert_called_once()
                command = child.call_args.args[0]
                if mode == "1":
                    self.assertEqual(command, [native])
                else:
                    self.assertEqual([Path(arg).name for arg in command], ["node", "cli.ts"])
                self.assertEqual(result["clean"], 1)
                self.assertEqual(ledger.read_bytes(), data)
