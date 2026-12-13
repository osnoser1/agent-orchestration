"""Merged-result evidence when another green change lands first."""

import json
import importlib.util
import io
import os
import shlex
import signal
import subprocess
import sys
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from tests._landing_adapter_fixture import LandingAdapterFixture
from tests import _isolation
from tests._isolation import isolate_module
from tests._output_contract import LINE_CHARS
from tests.test_behaviour import SKILL

setUpModule = isolate_module


class LandingStaleBase(LandingAdapterFixture, unittest.TestCase):
    def wait_for_pid(self, path):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            try:
                value = path.read_text()
                if value:
                    return int(value)
            except FileNotFoundError:
                pass
            time.sleep(0.01)
        self.fail(f"PID file did not appear: {path}")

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
        self.assertIn("hold landing", self.execute("merge", rc=3))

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
        command = [sys.executable, "-c", "import os; os.write(1, '€'.encode()+b'x'*8191); raise SystemExit(1)"]
        self.set_base_policy(self.base_policy() + f"- Merged-result check: {json.dumps(command)}\n")
        result = self.prepare(rc=3)
        self.assertIn("merged-result: " + "x" * 200, result)
        self.assertNotIn("�", result)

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

    def test_success_kills_background_writers_and_removes_tree(self):
        path = Path(__file__).resolve().parents[1] / "skills/agent-orchestration/scripts/orch_landing_preflight.py"
        spec = importlib.util.spec_from_file_location("landing_preflight_writers", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        for mode in ("files", "stdout"):
            with self.subTest(mode=mode):
                pidfile = self.root / f"writer-{mode}.pid"
                child = ("import os,sys,time; from pathlib import Path; "
                         f"Path({str(pidfile)!r}).write_text(str(os.getpid())); "
                         "i=0\nwhile True:\n"
                         + (" os.write(1, b'x'*4096)\n" if mode == "stdout" else
                            " for d in (os.environ['HOME'],os.environ['TMPDIR'],os.getcwd()):\n"
                            "  Path(d, str(i)).write_text('x')\n i+=1\n"))
                command = [sys.executable, "-c", "import subprocess,sys,time; from pathlib import Path; "
                           f"subprocess.Popen([sys.executable,'-c',{child!r}]); "
                           f"p=Path({str(pidfile)!r}); "
                           "deadline=time.monotonic()+3; "
                           "exec('while not p.exists() and time.monotonic()<deadline:\\n time.sleep(0.01)')"]
                with patch.object(module.tempfile, "tempdir", str(self.root)):
                    start = time.monotonic()
                    self.assertTrue(module._merged_result_check(str(self.checkout), self.base, self.head, command))
                    self.assertLess(time.monotonic() - start, 3)
                self.assert_stopped(self.wait_for_pid(pidfile))
                self.assertEqual(list(self.root.glob("orch-merged-result-*")), [])

    def test_operator_group_interrupt_kills_check(self):
        pidfile = self.root / "check.pid"
        child = ("import os,time; from pathlib import Path; "
                 f"Path({str(pidfile)!r}).write_text(str(os.getpid())); time.sleep(30)")
        self.set_base_policy(self.base_policy() + f"- Merged-result check: {json.dumps([sys.executable, '-c', child])}\n")
        def default_signals():
            # A runner that ignores these signals would otherwise pass SIG_IGN on to the operator.
            for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                signal.signal(sig, signal.SIG_DFL)
            signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGINT, signal.SIGTERM, signal.SIGHUP})

        def ignore_sighup():
            default_signals()
            signal.signal(signal.SIGHUP, signal.SIG_IGN)

        cases = ((signal.SIGINT, default_signals), (signal.SIGTERM, default_signals), (signal.SIGHUP, ignore_sighup))
        for sig, preexec in cases:
            with self.subTest(signal=sig):
                pidfile.unlink(missing_ok=True)
                env = dict(self.env)
                for key in ("HOME", "AGENT_ORCHESTRATION_ASSETS", "AO_PRIVATE_TERMS", "XDG_CONFIG_HOME"):
                    env.setdefault(key, os.environ[key])
                env["USERPROFILE"] = env["HOME"]
                env[_isolation._CHILD_STATE] = json.dumps(_isolation._protected)
                argv = [sys.executable, "-I", _isolation._BOOTSTRAP, str(SKILL / "scripts/orch.py"),
                        "land-check", "--repo", str(self.checkout), "--ref", self.ref, "--risk", "high",
                        "--adapter", str(self.adapter), "--target", self.ref, "--write-receipt", str(self.receipt),
                        "--catalog", str(self.catalog)]
                ignored = sig == signal.SIGHUP
                operator = subprocess.Popen(argv, cwd=self.root, env=env,
                                            stdout=subprocess.PIPE if ignored else subprocess.DEVNULL,
                                            stderr=subprocess.DEVNULL, start_new_session=True,
                                            preexec_fn=preexec, text=True)
                pid = None
                try:
                    pid = self.wait_for_pid(pidfile)
                    os.killpg(operator.pid, sig)
                    if ignored:
                        # An inherited SIG_IGN (nohup) survives: the check runs on and the
                        # operator still reports its normal action line.
                        os.kill(pid, signal.SIGKILL)
                        out, _ = operator.communicate(timeout=30)
                        self.assertRegex(out, r"(?m)^action: ")
                    else:
                        operator.wait(timeout=3)
                    self.assert_stopped(pid)
                finally:
                    if operator.poll() is None:
                        os.killpg(operator.pid, signal.SIGKILL)
                        operator.wait()
                    if pid is not None:
                        self.assert_stopped(pid)

    def load_preflight(self):
        path = Path(__file__).resolve().parents[1] / "skills/agent-orchestration/scripts/orch_landing_preflight.py"
        spec = importlib.util.spec_from_file_location("landing_preflight_signals", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def default_signal_state(self):
        # Do not inherit the runner's dispositions or mask (for example nohup or a blocked SIGTERM).
        signals = {signal.SIGINT: signal.default_int_handler, signal.SIGTERM: signal.SIG_DFL,
                   signal.SIGHUP: signal.SIG_DFL}
        for sig, handler in signals.items():
            self.addCleanup(signal.signal, sig, signal.signal(sig, handler))
        mask = signal.pthread_sigmask(signal.SIG_UNBLOCK, set(signals))
        self.addCleanup(signal.pthread_sigmask, signal.SIG_SETMASK, mask)

    def run_with_signal(self, module, sig, inject):
        """Run a check that would sleep 30 s; `inject` decides where the signal lands."""
        expected = KeyboardInterrupt if sig == signal.SIGINT else SystemExit
        spawned = []
        real_popen = subprocess.Popen

        def popen(*args, **kwargs):
            child = real_popen(*args, **kwargs)
            if kwargs.get("start_new_session"):  # the check, not git plumbing
                spawned.append(child)
                self.addCleanup(lambda: child.poll() is None and (child.kill(), child.wait()))
                if inject == "spawn":
                    os.kill(os.getpid(), sig)
            return child

        real_killpg = os.killpg

        def killpg(pid, signum):
            if inject == "cleanup" and spawned and pid == spawned[0].pid and signum == signal.SIGKILL:
                os.kill(os.getpid(), sig)  # lands inside the cleanup, before the group is killed
            return real_killpg(pid, signum)

        with patch.object(module.subprocess, "Popen", popen), patch.object(module.os, "killpg", killpg), \
                patch.object(module, "MERGED_RESULT_TIMEOUT", 0.3), redirect_stdout(io.StringIO()), \
                self.assertRaises(expected) as raised:
            module._merged_result_check(str(self.checkout), self.base, self.head,
                                        [sys.executable, "-c", "import time; time.sleep(30)"])
        if expected is SystemExit:
            self.assertEqual(raised.exception.code, 128 + sig)
        self.assertEqual(len(spawned), 1)
        self.assertIsNotNone(spawned[0].poll())
        self.assert_stopped(spawned[0].pid)

    def test_signal_during_spawn_or_cleanup_still_kills_check(self):
        module = self.load_preflight()
        self.default_signal_state()
        for inject in ("spawn", "cleanup"):
            for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                with self.subTest(inject=inject, signal=sig):
                    self.run_with_signal(module, sig, inject)
                    for each in (signal.SIGTERM, signal.SIGHUP):
                        self.assertIs(signal.getsignal(each), signal.SIG_DFL)
                    self.assertIs(signal.getsignal(signal.SIGINT), signal.default_int_handler)

    def test_off_main_thread_check_stays_in_operator_group(self):
        module = self.load_preflight()
        pidfile = self.root / "thread-check.pid"
        child = ("import os,time; from pathlib import Path; "
                 f"Path({str(pidfile)!r}).write_text(str(os.getpid())); time.sleep(30)")
        result = {}

        def run():
            with patch.object(module, "MERGED_RESULT_TIMEOUT", 3):
                result["ok"] = module._merged_result_check(str(self.checkout), self.base, self.head,
                                                           [sys.executable, "-c", child])

        before = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
        worker = threading.Thread(target=run)
        worker.start()
        pid = self.wait_for_pid(pidfile)
        try:
            # Off the main thread there are no handlers, so the check must share the operator's group
            # and receive group signals as it did before the check got its own session.
            self.assertEqual(os.getpgid(pid), os.getpgrp())
        finally:
            worker.join(10)
        self.assertFalse(worker.is_alive())
        self.assertIs(result["ok"], False)
        self.assert_stopped(pid)
        self.assertEqual(before, {sig: signal.getsignal(sig) for sig in before})

    def test_real_timeout_conflict_and_inherited_stdout(self):
        path = Path(__file__).resolve().parents[1] / "skills/agent-orchestration/scripts/orch_landing_preflight.py"
        spec = importlib.util.spec_from_file_location("landing_preflight_test", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        pidfile = self.root / "grandchild.pid"
        child = "import time; time.sleep(30)"
        spawn = ("import subprocess,sys; from pathlib import Path; "
                 f"p=subprocess.Popen([sys.executable, '-c', {child!r}]); "
                 f"Path({str(pidfile)!r}).write_text(str(p.pid)); ")
        with patch.object(module, "MERGED_RESULT_TIMEOUT", 3):
            start = time.monotonic()
            self.assertTrue(module._merged_result_check(str(self.checkout), self.base, self.head,
                                                        [sys.executable, "-c", spawn]))
            self.assertLess(time.monotonic() - start, 3)
            self.assert_stopped(self.wait_for_pid(pidfile))
            pidfile.unlink()
            with redirect_stdout(io.StringIO()) as out:
                self.assertFalse(module._merged_result_check(str(self.checkout), self.base, self.head,
                    [sys.executable, "-c", spawn + "import time; time.sleep(30)"]))
            self.assertIn("merged-result: timeout", out.getvalue())
            self.assert_stopped(self.wait_for_pid(pidfile))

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
