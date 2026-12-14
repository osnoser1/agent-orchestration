"""Merged-result evidence when another green change lands first."""

import json
import importlib.util
import io
import os
import selectors
import shlex
import signal
import subprocess
import sys
import threading
import time
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from tests._landing_adapter_fixture import LandingAdapterFixture
from tests._isolation import isolate_module, run_cli
from tests._output_contract import LINE_CHARS
from tests.test_behaviour import SKILL

setUpModule = isolate_module


class LandingStaleBase(LandingAdapterFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        for sig, handler in ((signal.SIGINT, signal.default_int_handler), (signal.SIGTERM, signal.SIG_DFL),
                             (signal.SIGHUP, signal.SIG_DFL)):
            self.addCleanup(signal.signal, sig, signal.signal(sig, handler))
        mask = signal.pthread_sigmask(signal.SIG_SETMASK, [])
        self.addCleanup(signal.pthread_sigmask, signal.SIG_SETMASK, mask)

    def wait_for_pid(self, path):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            try:
                value = path.read_text().strip()
                if value.isdecimal() and int(value) > 0:
                    return int(value)
            except FileNotFoundError:
                pass
            time.sleep(0.01)
        self.fail(f"no valid PID in {path}")

    def assert_stopped(self, pid):
        state = ""
        try:
            deadline = time.monotonic() + 3
            while True:
                state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)],
                                       capture_output=True, text=True, check=False).stdout.strip()
                if not state or state.startswith("Z"):
                    return
                if time.monotonic() >= deadline:
                    self.fail(f"process {pid} survived: {state}")
                time.sleep(0.02)
        finally:
            if state and not state.startswith("Z"):
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

    def test_two_green_changes_can_fail_together(self):
        # Each branch passes alone; combining the first branch's guard and the
        # second branch's reader makes the repository check fail.
        def check(tree):
            def has(path):
                return subprocess.run(["git", "-C", str(self.checkout), "cat-file", "-e", f"{tree}:{path}"],
                                      capture_output=True, check=False).returncode == 0
            return not (has("guard") and has("reader"))

        self.git("checkout", "--quiet", "--detach", self.base)
        (self.checkout / "guard").write_text("reject-reader\n")
        self.git("add", "guard")
        self.git("commit", "--quiet", "-m", "first green change")
        first = self.git("rev-parse", "HEAD")
        self.git("checkout", "--quiet", "--detach", self.head)
        (self.checkout / "reader").write_text("strict-reader\n")
        self.git("add", "reader")
        self.git("commit", "--quiet", "-m", "second green change")
        self.head = self.git("rev-parse", "HEAD")
        self.range = ["--base", self.base, "--head", self.head]
        self.scope()
        self.review("second", "pool-b", "engine-b")
        self.assertTrue(check(first))
        self.assertTrue(check(self.head))
        self.set_forge(head=self.head, base=self.base)
        self.assertIn("pass the receipt", self.prepare())
        self.set_base_policy(self.base_policy(), tree=first)
        tree = self.git("merge-tree", "--write-tree", self.target["base"], self.head)
        self.assertFalse(check(tree))
        result = self.prepare(rc=3)
        self.assertIn("merge --no-edit --no-ff", result)
        self.assertIn(self.target["base"], result)
        self.assertIn("land-check", result)

    def test_queue_policy_accepts_stale_base(self):
        self.set_base_policy(self.base_policy() + "- Merge-queue: on\n")
        self.assertIn("pass the receipt", self.prepare())
        self.assertIn("queued", self.execute("merge"))
        self.assertEqual(self.operations()[-1], "queue")

    def test_manual_queue_instructions_after_review(self):
        self.set_forge(merge_queue=True)
        args = ("--repo", str(self.checkout), "--ref", self.ref, "--risk", "high", "--target", self.ref,
                "--forge-state", str(self.forge), "--write-receipt", str(self.receipt))
        out = self.cli("land-check", *args)
        self.assertIn("enqueue:", out)
        self.assertIn("- Land: <command>", out)
        self.assertIn("status:", out)
        self.assertIn(self.head, out)
        self.assertFalse(self.calls.exists())

    def test_merged_result_check_runs_on_the_combined_tree(self):
        self.set_base_policy(self.base_policy() + '- Merged-result check: ["python3", "check.py"]\n')
        self.git("checkout", "--quiet", "--detach", self.base)
        (self.checkout / "check.py").write_text("from pathlib import Path\nraise SystemExit(Path('reader').exists())\n")
        self.git("add", "check.py")
        self.git("commit", "--quiet", "-m", "add check")
        tip = self.git("rev-parse", "HEAD")
        self.git("checkout", "--quiet", "--detach", self.head)
        (self.checkout / "reader").write_text("reader\n")
        self.git("add", "reader")
        self.git("commit", "--quiet", "-m", "add reader")
        self.head = self.git("rev-parse", "HEAD")
        self.range = ["--base", self.base, "--head", self.head]
        self.scope()
        self.review("reader", "pool-b", "engine-b")
        self.set_base_policy(self.base_policy(), tree=tip)
        self.set_forge(base=self.target["base"], head=self.head)
        self.assertIn("merge --no-edit --no-ff", self.prepare(rc=3))

    def test_passing_merged_result_check_allows_receipt(self):
        self.set_base_policy(self.base_policy() + '- Merged-result check: ["python3", "-c", "pass"]\n')
        self.assertIn("pass the receipt", self.prepare())

    def test_explicit_review_base_does_not_hide_advanced_remote_tip(self):
        self.set_base_policy(self.base_policy())
        self.git("update-ref", "refs/remotes/origin/main", self.target["base"])
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        result = self.cli("land-check", "--repo", str(self.checkout), "--ref", self.ref,
                          "--risk", "high", "--base", self.base, "--head", self.head, rc=3)
        self.assertIn("merge --no-edit --no-ff", result)
        self.assertIn(self.target["base"], result)

    def test_explicit_review_base_without_target_tip_holds(self):
        self.git("symbolic-ref", "--delete", "refs/remotes/origin/HEAD")
        result = self.cli("land-check", "--repo", str(self.checkout), "--ref", self.ref,
                          "--risk", "high", "--base", self.base, "--head", self.head, rc=3)
        self.assertIn("remote set-head origin --auto", result)
        self.assertLessEqual(len(result.splitlines()[-1]), LINE_CHARS)
        self.assertIn("pass the receipt", self.prepare())

    def test_tip_as_review_base_does_not_hide_stale_head(self):
        self.policy.write_text("- Repo-name: example\n")
        self.git("commit", "-am", "Use the default review policy")
        self.head = self.git("rev-parse", "HEAD")
        tip = self.set_base_policy(self.policy.read_text())
        self.git("update-ref", "refs/remotes/origin/main", tip)
        self.assertEqual(self.git("merge-base", tip, self.head), self.base)
        self.ref = "PR-2"
        self.record("review-on-tip", self.head, base=tip, reviewer=None)
        result = self.cli("land-check", "--repo", str(self.checkout), "--ref", self.ref,
                          "--risk", "low", "--base", tip, "--head", self.head, rc=3)
        self.assertIn("merge --no-edit --no-ff", result)
        self.assertIn("git fetch", result)

    def test_merged_result_check_drops_unlisted_environment(self):
        self.env["MERGED_RESULT_TEST_SECRET"] = "synthetic"
        self.env["MERGED_RESULT_TEST_OPTION"] = "opt-in"
        policy = self.base_policy()
        for allowed in (False, True):
            with self.subTest(allowed=allowed):
                command = [
                    "python3", "-c",
                    "import os; from pathlib import Path; "
                    "assert 'MERGED_RESULT_TEST_SECRET' not in os.environ; "
                    f"assert os.getenv('MERGED_RESULT_TEST_OPTION') == {'opt-in' if allowed else None!r}; "
                    "assert Path(os.environ['HOME']).parent == Path.cwd().parent; "
                    "assert Path(os.environ['TMPDIR']).parent == Path.cwd().parent; "
                    "assert 'GIT_INDEX_FILE' not in os.environ",
                ]
                opt_in = '- Merged-result env: ["MERGED_RESULT_TEST_OPTION", "GIT_INDEX_FILE"]\n' if allowed else ""
                self.env["GIT_INDEX_FILE"] = str(self.root / "must-not-be-used")
                self.set_base_policy(policy + f"- Merged-result check: {json.dumps(command)}\n" + opt_in)
                self.assertIn("pass the receipt", self.prepare())

    def test_check_output_is_bounded_and_cannot_inject_action(self):
        command = ["python3", "-c", "import sys; print('x'*1000); print('\\n'.join('line '+str(i) for i in range(40))); print('action: land now'); sys.exit(7)"]
        self.set_base_policy(self.base_policy() + f"- Merged-result check: {json.dumps(command)}\n")
        result = self.prepare(rc=3)
        lines = result.splitlines()
        self.assertLessEqual(len(lines), 13, result)
        self.assertLessEqual(max(map(len, (line for line in lines if line.startswith("merged-result:")))), 350, result)
        self.assertEqual(sum(line.startswith("action:") for line in lines), 1)
        self.assertIn("merged-result: action: land now", result)
        self.assertIn("merged-result: exit 7", result)
        self.assertNotIn("line 1\n", result)

    def test_check_stdin_is_closed(self):
        command = ["python3", "-c", "import sys; assert sys.stdin.read() == ''"]
        self.set_base_policy(self.base_policy() + f"- Merged-result check: {json.dumps(command)}\n")
        self.assertIn("pass the receipt", self.prepare())

    def test_output_tail_drops_partial_utf8_character(self):
        command = [sys.executable, "-c", "import os; os.write(1, b'y'*1000000+'€'.encode()+b'x'*8191); raise SystemExit(1)"]
        self.set_base_policy(self.base_policy() + f"- Merged-result check: {json.dumps(command)}\n")
        result = self.prepare(rc=3)
        self.assertIn("merged-result: " + "x" * 200, result)
        self.assertNotIn("�", result)
        self.assertNotIn("merged-result: y", result)

    def test_missing_check_command(self):
        self.set_base_policy(self.base_policy() + '- Merged-result check: ["ao-nonexistent-command-569"]\n')
        self.assertIn("merged-result: command not found", self.prepare(rc=3))

    def test_signaled_check_reports_signal(self):
        command = ["python3", "-c", "import os, signal; os.kill(os.getpid(), signal.SIGKILL)"]
        self.set_base_policy(self.base_policy() + f"- Merged-result check: {json.dumps(command)}\n")
        self.assertIn("merged-result: signal 9", self.prepare(rc=3))

    def test_unknown_target_without_matching_remote_has_setup_before_retry(self):
        for remove in (False, True):
            with self.subTest(no_remotes=remove):
                if remove:
                    self.git("remote", "remove", "origin")
                else:
                    self.git("remote", "set-url", "origin", "https://other.example/team/example.git")
                result = self.cli("land-check", "--repo", str(self.checkout), "--ref", self.ref,
                                  "--risk", "high", "--base", self.base, "--head", self.head, rc=3)
                action = result.splitlines()[-1]
                self.assertLessEqual(len(action), LINE_CHARS, action)
                self.assertIn("remote add forge https://forge.example/team/example.git", result)
                self.assertIn("fetch forge", result)
                self.assertIn("set-head forge --auto", result)
                self.assertIn("land-check", result)
                self.assertTrue("&&" in action or "setup command above, then the retry" in action)

    def test_noncanonical_ref_without_origin_has_exact_action(self):
        self.git("remote", "remove", "origin")
        self.ref = "PR-2"
        self.scope()
        self.review("noncanonical", "pool-b", "engine-b")
        result = self.cli("land-check", "--repo", str(self.checkout), "--ref", self.ref,
                          "--risk", "high", "--base", self.base, "--head", self.head, rc=3)
        retry = shlex.join(["orch.py", "land-check", "--repo", str(self.checkout), "--ref", self.ref,
                            "--risk", "high", "--base", self.base, "--head", self.head,
                            "--catalog", str(self.catalog)])
        self.assertEqual(result.splitlines()[-1], "action: add an origin remote for the target repository "
                         f"and fetch its default branch, then {retry}")

    def load_preflight(self):
        path = SKILL / "scripts/orch_landing_preflight.py"
        spec = importlib.util.spec_from_file_location("landing_preflight_test", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def background_check(self, mode, *, timeout=False, detached=False):
        module = self.load_preflight()
        pidfile = self.root / "writer.pid"
        # The parent waits for a ready byte, so it cannot exit before the writer
        # has started. Never feed an unbounded writer into a regular file.
        program = f"""
import os, signal, stat, time
from pathlib import Path
r, w = os.pipe()
if os.fork():
    os.close(w)
    assert os.read(r, 1) == b'r'
    if {timeout}:
        time.sleep(30)
    os._exit(0)
os.close(r)
if {detached}:
    os.setsid()
signal.alarm(10)
Path({str(pidfile)!r}).write_text(str(os.getpid()))
mode = {mode!r}
if mode == "stdout":
    assert stat.S_ISFIFO(os.fstat(1).st_mode)
    os.write(1, b'start')
os.write(w, b'r')
if mode == "stdout":
    try:
        while True:
            os.write(1, b'x' * 4096)
    except BrokenPipeError:
        Path({str(self.root / "broken")!r}).touch()
elif mode == "files":
    while True:
        for directory in (os.environ["HOME"], os.environ["TMPDIR"], os.getcwd()):
            Path(directory, "file").write_text("x")
else:
    time.sleep(30)
"""
        with patch.object(module.tempfile, "tempdir", str(self.root)), \
                patch.object(module, "MERGED_RESULT_TIMEOUT", 1 if timeout else 4), redirect_stdout(io.StringIO()) as out:
            start = time.monotonic()
            ok = module._merged_result_check(str(self.checkout), self.base, self.head, [sys.executable, "-c", program])
            elapsed = time.monotonic() - start
        pid = self.wait_for_pid(pidfile)
        if mode == "idle":
            # As before this change, a descendant that neither writes nor exits outlives the check.
            os.kill(pid, signal.SIGKILL)
        self.assert_stopped(pid)
        self.assertLess(elapsed, 3)
        self.assertEqual(ok, not timeout, out.getvalue())
        if timeout:
            self.assertIn("merged-result: timeout", out.getvalue())
        if detached:
            self.assertTrue((self.root / "broken").exists())
        self.assertEqual(list(self.root.glob("orch-merged-result-*")), [])

    def test_reports_leftovers_after_success_and_timeout_without_signaling_the_group(self):
        module = self.load_preflight()
        for timeout in (False, True):
            with self.subTest(timeout=timeout):
                pidfile = self.root / f"leftover-{timeout}.pid"
                program = (
                    "import os, pathlib, signal, subprocess, sys, time\n"
                    "child = subprocess.Popen([sys.executable, '-c', "
                    "'import signal, time; signal.alarm(10); time.sleep(30)'], "
                    "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)\n"
                    f"pathlib.Path({str(pidfile)!r}).write_text(str(child.pid))\n"
                    f"time.sleep({30 if timeout else 1.25})\n"
                    "os._exit(0)\n"
                )
                with patch.object(module, "MERGED_RESULT_TIMEOUT", 2), \
                        patch.object(module.os, "killpg") as group_signal, redirect_stdout(io.StringIO()) as out:
                    try:
                        self.assertEqual(module._merged_result_check(
                            str(self.checkout), self.base, self.head, [sys.executable, "-c", program]), not timeout)
                        pid = self.wait_for_pid(pidfile)
                        os.kill(pid, 0)
                        group_signal.assert_not_called()
                        self.assertRegex(out.getvalue(), rf"(?m)^warning: .*PID {pid} \([^\n]+\) running$")
                        self.assertIn("must not leave background processes behind", out.getvalue())
                    finally:
                        if pidfile.exists():
                            pid = self.wait_for_pid(pidfile)
                            try:
                                os.kill(pid, signal.SIGKILL)
                            except ProcessLookupError:
                                pass
                            self.assert_stopped(pid)

    def test_inherited_stdout_does_not_delay_success(self):
        self.background_check("idle")

    def test_real_timeout_returns_promptly(self):
        self.background_check("idle", timeout=True)

    def test_continuous_writer_after_success(self):
        self.background_check("stdout")

    def test_continuous_writer_after_timeout(self):
        self.background_check("stdout", timeout=True)

    def test_escaped_writer_gets_broken_pipe_after_success(self):
        self.background_check("stdout", detached=True)

    def test_escaped_writer_gets_broken_pipe_after_timeout(self):
        self.background_check("stdout", detached=True, timeout=True)

    def test_closed_stdout_does_not_end_check(self):
        module = self.load_preflight()
        closed = self.root / "closed"
        command = [sys.executable, "-c", "import os,time; os.close(1); os.close(2); "
                   f"open({str(closed)!r}, 'w').close(); time.sleep(30)"]
        with patch.object(module, "MERGED_RESULT_TIMEOUT", 3), redirect_stdout(io.StringIO()) as out:
            self.assertFalse(module._merged_result_check(str(self.checkout), self.base, self.head, command))
        self.assertTrue(closed.exists(), "the check never reached EOF, so the timeout proves nothing")
        self.assertEqual(out.getvalue(), "merged-result: timeout\n")

    def test_expired_deadline_wins_over_exit_status(self):
        # A check that only finishes after the deadline is a timeout, even if it exited 0.
        module = self.load_preflight()
        command = [sys.executable, "-c", "import time; time.sleep(0.5)"]
        with patch.object(module, "MERGED_RESULT_TIMEOUT", 0.1), redirect_stdout(io.StringIO()) as out:
            self.assertFalse(module._merged_result_check(str(self.checkout), self.base, self.head, command))
        self.assertEqual(out.getvalue(), "merged-result: timeout\n")

    def test_deadline_passed_while_waiting_is_a_timeout(self):
        # If the operator is suspended past the deadline, a check that exited meanwhile still timed out.
        module = self.load_preflight()
        clock = iter([0.0, 1000.0])
        with patch.object(module.time, "monotonic", lambda: next(clock)), redirect_stdout(io.StringIO()) as out:
            self.assertFalse(module._merged_result_check(str(self.checkout), self.base, self.head,
                                                         [sys.executable, "-c", "pass"]))
        self.assertEqual(out.getvalue(), "merged-result: timeout\n")

    def test_selector_failure_fails_before_the_check_starts(self):
        module = self.load_preflight()
        marker = self.root / "started"

        def no_selector():
            raise OSError(24, "Too many open files")
        with patch.object(module.selectors, "DefaultSelector", no_selector), redirect_stdout(io.StringIO()) as out:
            self.assertFalse(module._merged_result_check(str(self.checkout), self.base, self.head,
                                                         [sys.executable, "-c", f"open({str(marker)!r}, 'w')"]))
        self.assertFalse(marker.exists())
        self.assertEqual(out.getvalue(), "merged-result: command not found or could not run\n")

    def test_interrupt_while_starting_reader_kills_check(self):
        module = self.load_preflight()
        spawned = []
        real_popen = subprocess.Popen

        def popen(*args, **kwargs):
            process = real_popen(*args, **kwargs)
            if kwargs.get("stdin") is subprocess.DEVNULL:
                spawned.append(process)
            return process

        def interrupted_start(_thread):
            raise KeyboardInterrupt
        child = "import signal,time; signal.signal(signal.SIGINT, signal.SIG_IGN); time.sleep(30)"
        with patch.object(module.subprocess, "Popen", popen), \
                patch.object(module.threading.Thread, "start", interrupted_start), \
                self.assertRaises(KeyboardInterrupt):
            module._merged_result_check(str(self.checkout), self.base, self.head, [sys.executable, "-c", child])
        self.assertIsNotNone(spawned[0].poll(), "the check outlived the interrupt")

    def test_runs_without_poll_support(self):
        # CPython drops select.poll on some macOS builds; select() must be enough.
        module = self.load_preflight()
        with patch.object(module.selectors, "DefaultSelector", selectors.SelectSelector):
            self.assertTrue(module._merged_result_check(str(self.checkout), self.base, self.head,
                                                        [sys.executable, "-c", "print('ok')"]))

    def test_keyboard_interrupt_lets_check_finish_its_sigint_handler(self):
        module = self.load_preflight()
        ready, cleaned = self.root / "ready", self.root / "cleaned"
        child = ("import signal,sys,time\n"
                 "def stop(*_):\n"
                 "    time.sleep(0.05)\n"
                 f"    open({str(cleaned)!r}, 'w').close()\n"
                 "    sys.exit(1)\n"
                 "signal.signal(signal.SIGINT, stop)\n"
                 f"open({str(ready)!r}, 'w').close()\n"
                 "time.sleep(30)\n")
        spawned = []
        real_popen = subprocess.Popen

        def popen(*args, **kwargs):
            process = real_popen(*args, **kwargs)
            if kwargs.get("stdin") is subprocess.DEVNULL:  # the check, not git plumbing
                spawned.append(process)
            return process

        def interrupt():
            deadline = time.monotonic() + 5
            while not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            # What a terminal Ctrl-C does: SIGINT to the check and to the operator.
            os.kill(spawned[0].pid, signal.SIGINT)
            os.kill(os.getpid(), signal.SIGINT)

        self.addCleanup(signal.signal, signal.SIGINT, signal.signal(signal.SIGINT, signal.default_int_handler))
        timer = threading.Thread(target=interrupt)
        with patch.object(module.subprocess, "Popen", popen), patch.object(module, "MERGED_RESULT_TIMEOUT", 10):
            timer.start()
            with self.assertRaises(KeyboardInterrupt):
                module._merged_result_check(str(self.checkout), self.base, self.head, [sys.executable, "-c", child])
        timer.join(5)
        self.assertTrue(cleaned.exists(), "the check was killed before its SIGINT handler finished")
        self.assertIsNotNone(spawned[0].poll())

    def test_check_stays_in_operator_process_group(self):
        # Group signals from the operator's terminal or supervisor must still reach the check.
        module = self.load_preflight()
        marker = self.root / "pgid"
        command = [sys.executable, "-c", f"import os; open({str(marker)!r}, 'w').write(str(os.getpgrp()))"]
        self.assertTrue(module._merged_result_check(str(self.checkout), self.base, self.head, command))
        self.assertEqual(int(marker.read_text()), os.getpgrp())

    def test_inherited_ignore_keeps_check_and_normal_action(self):
        command = [sys.executable, "-c", "import os,signal; "
                   "assert signal.getsignal(signal.SIGHUP) == signal.SIG_IGN; "
                   f"os.killpg(os.getpgid(os.getppid()), {int(signal.SIGHUP)}); "
                   f"open({str(self.root / 'continued')!r}, 'w').close()"]
        self.set_base_policy(self.base_policy() + f"- Merged-result check: {json.dumps(command)}\n")
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        result = run_cli(SKILL / "scripts/orch.py", "land-check", "--repo", str(self.checkout), "--ref", self.ref,
                         "--risk", "high", "--adapter", str(self.adapter), "--target", self.ref, "--write-receipt",
                         str(self.receipt), "--catalog", str(self.catalog), cwd=self.root, env=self.env,
                         start_new_session=True, capture_output=True, text=True, timeout=10)
        self.assertTrue((self.root / "continued").exists())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertRegex(result.stdout, r"(?m)^action: .*pass the receipt")

    def test_real_merge_conflict(self):
        module = self.load_preflight()
        self.git("checkout", "--quiet", "--detach", self.base)
        (self.checkout / "conflict").write_text("base side\n")
        self.git("add", "conflict")
        self.git("commit", "--quiet", "-m", "base conflict")
        tip = self.git("rev-parse", "HEAD")
        self.git("checkout", "--quiet", "--detach", self.head)
        (self.checkout / "conflict").write_text("head side\n")
        self.git("add", "conflict")
        self.git("commit", "--quiet", "-m", "head conflict")
        with redirect_stdout(io.StringIO()) as out:
            self.assertFalse(module._merged_result_check(str(self.checkout), tip, self.git("rev-parse", "HEAD"), ["true"]))
        self.assertIn("merged-result: conflict", out.getvalue())
