"""Exercise an explicit Node or native entry with only disposable state."""

import fcntl
import json
import os
from pathlib import Path
import runpy
import select
import shlex
import signal
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch


ENGINE = Path(__file__).resolve().parents[1]
SCRIPT = ENGINE.parent / "skills/agent-orchestration/scripts/orch.py"
ENTRY = sys.argv[1:]
LOG = ["log", "--ledger", "ledger.jsonl", "--ref", "sample", "--complexity", "standard",
       "--risk", "low", "--provider", "codex", "--model", "gpt-6.2-sol", "--effort", "low"]


AUDITED_ENTRY = """
import os, runpy, sys
def reject_interpreter(event, args):
    if event == "open" and os.environ.get("AUDIT_FILES") and isinstance(args[0], str):
        path = os.path.abspath(args[0])
        if path.startswith(os.getcwd() + "/") or "/engine/" in path:
            print("opened", path, file=sys.stderr)
        if path == os.environ.get("AGENT_ORCHESTRATION_ASSETS") and os.environ.get("DENY_ASSETS"):
            raise PermissionError("unreadable assets")
    if event in {"subprocess.Popen", "os.posix_spawn", "os.exec", "os.system", "os.fork", "os.forkpty"}:
        if event == "subprocess.Popen" and args[0] == "git":
            return
        print("unexpected process:", event, args[:1], file=sys.stderr, flush=True)
        os._exit(97)
sys.addaudithook(reject_interpreter)
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""


class BridgeChecks(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.ledger = self.root / "ledger.jsonl"
        self.calls = self.root / "calls"
        self.env = {"HOME": str(self.root), "PATH": str(self.root) + os.pathsep + os.environ["PATH"], "LANG": "C.UTF-8"}
        shim = self.root / "python3"
        shim.write_text('#!/bin/sh\necho "$1" >> calls\nexec ' + shlex.quote(sys.executable) + ' "$@"\n')
        shim.chmod(0o700)

    def invoke(self, entry, args, children, data=b""):
        self.calls.write_bytes(b"")
        result = subprocess.run([*entry, *args], input=data, capture_output=True, timeout=30,
                                cwd=self.root, env=self.env)
        self.assertEqual(self.calls.read_text().splitlines(), ["-I"] * children, result.stderr)
        return result.returncode, result.stdout, result.stderr

    def test_fork_audit_events(self):
        script = self.root / "fork.py"
        script.write_text("import sys\nsys.audit(sys.argv[1])\n")
        entry = [sys.executable, "-I", "-c", AUDITED_ENTRY, script]
        for event in ("os.fork", "os.forkpty"):
            status, _, errors = self.invoke(entry, [event], 0)
            self.assertEqual(status, 97, errors)
            self.assertIn(event.encode(), errors)

    def test_interpreter_counts(self):
        for name in ("python", "node"):
            shim = self.root / name
            shim.write_text('#!/bin/sh\necho unexpected >> calls\nexit 99\n')
            shim.chmod(0o700)
        for engine in ("python", "hybrid", "ts"):
            for pin in ("", engine):
                self.env["AO_ENGINE"] = engine if not pin else ""
                assets = self.root / "assets.yaml"
                assets.write_text(f"preferences:\n  runtime:\n    engine: {pin or engine}\n" if pin else "preferences: {}\n")
                self.env["AGENT_ORCHESTRATION_ASSETS"] = str(assets)
                for args in (["severity"], ["check"], ["history"], ["select", "--complexity", "standard",
                             "--risk", "low", "--available", "codex:gpt-6.2-sol"]):
                    with self.subTest(args=args, pin=pin, engine=engine):
                        entry = [sys.executable, "-I", "-c", AUDITED_ENTRY, SCRIPT]
                        status, _, errors = self.invoke(entry, args, 0)
                        self.assertEqual(status, 0, errors)
                        self.assertEqual(self.invoke(ENTRY, args, 1)[0], status)

    def test_hot_path_file_access(self):
        assets = self.root / "assets.yaml"
        assets.write_text("preferences: {}\n")
        self.env.update(AUDIT_FILES="1", AGENT_ORCHESTRATION_ASSETS=str(assets))
        entry = [sys.executable, "-I", "-c", AUDITED_ENTRY, SCRIPT]
        for deny in ("", "1"):
            self.env["DENY_ASSETS"] = deny
            for args in (["hook", "probe"], ["select", "--complexity", "standard", "--risk", "low",
                                            "--available", "codex:gpt-6.2-sol"]):
                accesses = []
                for engine in ("python", "hybrid"):
                    self.env["AO_ENGINE"] = engine
                    status, _, errors = self.invoke(entry, args, 0, b"{}")
                    opened = [line for line in errors.splitlines() if line.startswith(b"opened ")]
                    accesses.append((status, opened))
                    if args[0] == "hook":
                        self.assertEqual((status, opened), (0, []))
                    else:
                        self.assertIn(b"opened " + bytes(assets), opened)
                self.assertEqual(*accesses)

    def test_lossy_environment_name(self):
        for name in (b"K\xff", "K\ufffd", b"K\xc0\xaf"):
            with self.subTest(name=name):
                self.env[name] = "v"
                status, stdout, stderr = self.invoke(ENTRY, LOG, 0)
                self.assertEqual((status, stdout), (2, b""))
                self.assertIn(b"action:", stderr)
                self.assertFalse(self.ledger.exists())
                del self.env[name]

    def test_environment_preserved(self):
        keys = ("SHLVL", "PWD", "OLDPWD", "_", "IFS", "SHELLOPTS", "BASHOPTS")
        self.env.update(dict.fromkeys(keys, "original"))
        (self.root / "python3").write_text(f"""#!{sys.executable}
import os, sys
open("calls", "w").write(sys.argv[1])
for key in {keys!r}:
    assert os.environ[key] == "original", key
""")
        for mode in ("severity", "--rpc"):
            self.assertEqual(self.invoke(ENTRY, [mode], 1), (0, b"", b""))

    def test_rpc_missing_python(self):
        self.env["PATH"] = str(self.root)
        (self.root / "python3").unlink()
        status, output, errors = self.invoke(ENTRY, ["--rpc"], 0, b"{}")
        self.assertNotEqual(status, 0)
        self.assertIn(b"ENOENT", errors)
        reply = json.loads(output)
        self.assertEqual((reply["jsonrpc"], reply["id"], reply["error"]["code"]), ("2.0", None, -32603))

    def test_signal_escalation(self):
        (self.root / "python3").write_text(f"""#!{sys.executable}
import signal, sys
signal.signal(signal.SIGINT, lambda *_: print("INT", file=sys.stderr, flush=True))
print("ready", file=sys.stderr, flush=True)
while True:
    signal.pause()
""")
        for mode in ("severity", "--rpc"):
            with subprocess.Popen([*ENTRY, mode], cwd=self.root, env=self.env, start_new_session=True,
                                  stderr=subprocess.PIPE, stdout=subprocess.PIPE) as parent:
                try:
                    for line, sig in ((b"ready\n", signal.SIGINT), (b"INT\n", signal.SIGTERM)):
                        self.assertTrue(select.select([parent.stderr], [], [], 5)[0])
                        self.assertEqual(parent.stderr.readline(), line)
                        parent.send_signal(sig)
                    self.assertEqual(parent.wait(timeout=5), 143)
                finally:
                    if parent.returncode is None:
                        os.killpg(parent.pid, signal.SIGKILL)

    def test_single_overflow_prevents_mutation(self):
        request = {"jsonrpc": "2.0", "id": "replace", "method": "mutate",
                   "params": {"command": LOG[0], "argv": LOG[1:]}}
        for number in ("9" * 309, "9" * 4300, "9" * 5000, "1e999"):
            with self.subTest(digits=len(number)):
                data = json.dumps(request).replace('"replace"', number).encode()
                status, output, errors = self.invoke(ENTRY, ["--rpc"], 1, data)
                self.assertFalse(self.ledger.exists())
                self.assertEqual((status, errors), (0, b""))
                reply = json.loads(output)
                self.assertEqual((reply["id"], reply["error"]["code"]), (None, -32600))

    def test_signal_exit_status(self):
        shim = self.root / "python3"
        signals = [signal.SIGTERM, signal.SIGKILL, signal.SIGUSR1]
        for sig in signals:
            shim.write_text(f'#!/bin/sh\necho "$1" >> calls\nkill -{int(sig)} $$\n')
            for mode in ("severity", "--rpc"):
                with self.subTest(sig=sig, mode=mode):
                    status, output, _ = self.invoke(ENTRY, [mode], 1)
                    self.assertEqual((status, output), (128 + sig, b""))

    def test_batch_keeps_valid_replies(self):
        query = {"jsonrpc": "2.0", "method": "query", "params": {"command": "severity"}}
        invalid = {"jsonrpc": "2.0", "method": "mutate", "id": 10**400,
                   "params": {"command": LOG[0], "argv": LOG[1:]}}
        batch = [{**query, "id": 2**54 + 1}, invalid, query, {**query, "id": 2}]
        for number in ("1" + "0" * 400, "1e999", "9" * 5000):
            with self.subTest(digits=len(number)):
                data = json.dumps(batch).replace(str(invalid["id"]), number).encode()
                status, output, errors = self.invoke(ENTRY, ["--rpc"], 1, data)
                self.assertEqual((status, errors), (0, b""))
                replies = json.loads(output)
                self.assertIsInstance(replies, list)
                self.assertEqual([item["id"] for item in replies], [2**54 + 1, None, 2])
                self.assertEqual(replies[1]["error"]["code"], -32600)
                self.assertEqual(replies[0]["result"], replies[2]["result"])
                self.assertFalse(self.ledger.exists())

    def test_lossy_process_input(self):
        for path, value in ((b"led\xff.jsonl", "ok"), ("led\ufffd.jsonl", "ok"),
                            ("ok.jsonl", b"a\xffb"), ("ok.jsonl", "a\ufffdb")):
            with self.subTest(path=path, value=value):
                self.env["AO_PROBE"] = value
                status, stdout, stderr = self.invoke(ENTRY, [*LOG[:2], path, *LOG[3:]], 0)
                self.assertEqual(status, 2)
                self.assertEqual(stdout, b"")
                self.assertIn(b"action: ", stderr)
                self.assertIn(b"python3", stderr)
                self.assertFalse(list(self.root.glob("*.jsonl")))

    def test_invalid_rpc_utf8(self):
        for locale in ("C", "C.UTF-8", "en_US.UTF-8", ""):
            with self.subTest(locale=locale):
                self.env["LANG"] = locale
                data = b'{"jsonrpc":"2.0","id":"\xff","method":"query","params":{"command":"severity"}}'
                status, output, errors = self.invoke(ENTRY, ["--rpc"], 1, data)
                self.assertEqual((status, errors), (0, b""))
                self.assertEqual(json.loads(output)["error"]["code"], -32700)

    def test_invalid_reply(self):
        shim = self.root / "python3"
        for raw, expected in (('{"id":"recover","result":false}', "recover"),
                              ('{"id":0.5,"error":false}', 0.5), ("bad json", None)):
            shim.write_text('#!/bin/sh\necho "$1" >> calls\ncat >/dev/null\necho ' + shlex.quote(raw) + '\n')
            self.assert_internal_error(b"{}", expected)

    def assert_internal_error(self, request, expected):
        status, output, errors = self.invoke(ENTRY, ["--rpc"], 1, request)
        self.assertNotEqual(status, 0)
        self.assertNotIn(b"at ", errors)
        reply = json.loads(output)
        self.assertEqual((reply["id"], reply["error"]["code"]), (expected, -32603))

    def test_cli_parity(self):
        cases = [[], ["--"], ["--", "severity"], ["severity", "--"], ["-h"], ["--version"],
                 ["--ledger=with space.jsonl"], ["--rpc", "x"], ["hook"], ["hook", "probe", "x"],
                 ["hook", "-h"], ["hook", "foo"], ["severity", "--json"], ["check"], ["select", "--help"],
                 ["dispatch-check", "--ref", "sample", "--expected", "codex:gpt-6.2-sol@low", "--observed", "-"]]
        statuses = set()
        for args in cases:
            with self.subTest(args=args):
                expected = self.invoke([sys.executable, "-I", SCRIPT], args, 0)
                statuses.add(expected[0])
                self.assertEqual(self.invoke(ENTRY, args, int(args[:1] != ["hook"])), expected)
        self.assertEqual(statuses, {0, 1, 2})

    def test_combined_stream(self):
        (self.root / "python3").write_text('#!/bin/sh\nprintf first\nprintf second >&2\nprintf third\nexit 7\n')
        result = subprocess.run([*ENTRY, "severity"], cwd=self.root, env=self.env, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, timeout=30)
        self.assertEqual((result.returncode, result.stdout), (7, b"firstsecondthird"))

    def test_cli(self):
        for args in (["severity"], ["--help"], ["--harness", "bad harness", "severity"],
                     ["history", "--ledger", "file with spaces"], ["not-a-command"]):
            with self.subTest(args=args):
                expected = self.invoke([sys.executable, "-I", SCRIPT], args, 0)
                self.assertEqual(self.invoke(ENTRY, args, 1), expected)
        self.assertEqual(self.invoke(ENTRY, ["hook", "probe"], 0, b"{}"), (0, b"", b""))

    def test_cli_inherits_stdin(self):
        args = ["dispatch-check", "--ref", "sample", "--expected", "codex:gpt-6.2-sol@low",
                "--observed", "-", "--ledger", self.ledger.name]
        expected = self.invoke([sys.executable, "-I", SCRIPT], args, 0, b"[]")
        self.assertNotEqual(expected, self.invoke([sys.executable, "-I", SCRIPT], args, 0))
        self.assertEqual(self.invoke(ENTRY, args, 1, b"[]"), expected)

    def rpc(self, request):
        status, output, errors = self.invoke(ENTRY, ["--rpc"], 1, json.dumps(request).encode())
        self.assertEqual((status, errors), (0, b""))
        return json.loads(output) if output else None

    def test_private_contracts(self):
        self.env["AO_INTERNAL_STREAM"] = "contracts"
        events = json.loads((ENGINE / "contracts/events-v1.json").read_text())
        data = json.dumps([json.loads(row) for row in events]).encode()
        self.assertEqual(self.invoke(ENTRY, [], 0, data), (0, b"8\n", b""))
        self.assertEqual(self.invoke(ENTRY, [], 0, b'[{}]')[:2], (1, b""))
        golden = json.loads((ENGINE / "contracts/wire-v1.json").read_text())["page_stdout"]
        page = json.loads(golden)
        signature = page["next_cursor"].split("-")[1]
        page.update(truncated=False, next_cursor=None)
        page["data"]["plans"].append({"plan": "b", "note": "é" * 8192})
        for offset in (0, 1):
            data = json.dumps(dict(page=page, signature=signature, offset=offset), ensure_ascii=False).encode()
            status, output, errors = self.invoke(ENTRY, [], 0, data)
            self.assertEqual((status, errors), (0, b""))
            self.assertLessEqual(len(output), 16384)
            if offset == 0:
                self.assertEqual(output, golden.encode())
            else:
                self.assertEqual(json.loads(output)["data"]["plans"], [{"plan": "b", "omitted": True}])
                self.assertIsNone(json.loads(output)["next_cursor"])

    def test_utf8_page_boundary(self):
        self.env["AO_INTERNAL_STREAM"] = "contracts"
        golden = json.loads((ENGINE / "contracts/wire-v1.json").read_text())["page_stdout"]
        page = json.loads(golden)
        signature = page["next_cursor"].split("-")[1]
        plan = page["data"]["plans"][0]
        plan["note"] = "é"
        available = 16384 - len((json.dumps(page, ensure_ascii=False, separators=(",", ":")) + "\n").encode())
        plan["note"] += "a" * available
        page["data"]["plans"].append({"plan": "b"})
        page.update(truncated=False, next_cursor=None)
        for extra in ("", "x"):
            plan["note"] += extra
            data = json.dumps(dict(page=page, signature=signature, offset=0), ensure_ascii=False).encode()
            status, output, errors = self.invoke(ENTRY, [], 0, data)
            self.assertEqual((status, errors), (0, b""))
            self.assertEqual(len(output) == 16384, not extra)
            self.assertEqual(json.loads(output)["data"]["plans"][0].get("omitted", False), bool(extra))

    def test_split_review_projection(self):
        core = runpy.run_path(str(SCRIPT))["_implementation"]
        policy = SimpleNamespace(ledger_path=self.ledger, repo="app", aliases={"old": "app"},
                                 trusted_names={"app"}, ref="PR-7")
        review = dict(event="review-round", repo="old", ref="PR 7", run_id="one", result="findings")
        scope = dict(base="a" * 40, head="b" * 40, old_base="c" * 40, old_head="d" * 40, dirty=False)
        dispatcher = core.command_dispatcher()
        with patch.dict(os.environ, self.env, clear=True), core._ledger.ledger_settings(layout="split", rotate_bytes=1):
            store = core._ledger.backend(self.ledger)
            for row in (dict(review, scope="range-diff", **scope), dict(review, event="quota-sample"),
                        dict(review, scope="merge-resolution", run_id="two", resolves=["one"], **scope),
                        dict(review, result="clean"), dict(review, event="self-review")):
                store.append_decision(row)
            before = {path: path.read_bytes() for path in self.root.iterdir() if path.is_file()}
            expected = dispatcher._shadow(["_review_summary"], {}, policy, legacy=True)
            self.assertEqual(expected, {"findings": 1, "clean": 1, "design-gap": 0, "regression": 0})
            os.environ["AO_ENGINE"] = "hybrid"
            native = ENTRY[0] if len(ENTRY) == 1 else None
            with patch.object(subprocess, "Popen", wraps=subprocess.Popen) as spawn:
                actual = dispatcher._shadow(["_review_summary"], {}, policy, legacy=True, native_entry=native)
            self.assertEqual(actual, expected)
            spawn.assert_called_once()
            self.assertEqual([Path(arg).resolve() for arg in spawn.call_args.args[0]], [Path(arg).resolve() for arg in ENTRY])
            self.assertEqual({path: path.read_bytes() for path in self.root.iterdir() if path.is_file()}, before)

    def test_private_stream(self):
        self.env["AO_INTERNAL_STREAM"] = "reviews"
        row = b'{"event":"ReviewRoundRecorded","run_id":"r","result":"clean"}\n'
        end = b'{"end":1}\n'
        for bad in (b"", row, end, row + end + row, row + end[:-1], b"x" * 16384, b"{}\n" + end):
            self.assertEqual(self.invoke(ENTRY, [], 0, bad)[:2], (1, b""))
        status, output, errors = self.invoke(ENTRY, [], 0, row + end)
        self.assertEqual((status, errors), (0, b""))
        self.assertEqual(json.loads(output), {"clean": 1, "findings": 0, "regression": 0, "design-gap": 0})

    def test_wire(self):
        wire = json.loads((ENGINE / "contracts/wire-v1.json").read_text())
        for case in wire["rpc"]:
            if case.get("encoder_only"):
                continue
            with self.subTest(request=case["request"]):
                self.assertEqual(self.rpc(case["request"]), case["response"])
        for malformed in (b"{", b"NaN", b"1e999"):
            status, data, _ = self.invoke(ENTRY, ["--rpc"], 1, malformed)
            self.assertEqual(status, 0)
            self.assertEqual(json.loads(data)["error"]["code"], -32700)

    def test_structured_behavior(self):
        args = ["board", "--json", "--plans-dir", ".", "--now", "2026-11-20T21:00:00Z"]
        status, output, errors = self.invoke([sys.executable, "-I", SCRIPT], args, 0)
        self.assertEqual((status, errors), (0, b""))
        reply = self.rpc({"jsonrpc": "2.0", "id": 1, "method": "query",
                          "params": {"command": args[0], "argv": args[1:]}})
        self.assertEqual(reply["result"], {"status": 0, "stderr": "", "output": json.loads(output)})

    def test_mixed_batch_observes_mutation_in_order(self):
        query = {"jsonrpc": "2.0", "method": "query", "params": {"command": "history",
                 "argv": ["--ledger", self.ledger.name]}}
        mutation = {"jsonrpc": "2.0", "method": "mutate", "params": {"command": LOG[0], "argv": LOG[1:]}}
        replies = self.rpc([{**query, "id": 1}, mutation, {**query, "id": 2**54 + 1}])
        self.assertEqual([item["id"] for item in replies], [1, 2**54 + 1])
        self.assertNotIn("sample:", replies[0]["result"]["stdout"])
        self.assertIn("sample:", replies[1]["result"]["stdout"])
        self.assertEqual(json.loads(self.ledger.read_text())["ref"], "sample")

    def pause_writer(self):
        (self.root / "pause.py").write_text("""
import os, runpy, signal, sys
def audit(event, args):
    if event == 'open' and str(args[0]).endswith('ledger.jsonl') and args[1] == 'a+':
        signal.pthread_sigmask(signal.SIG_BLOCK, [signal.SIGUSR1])
        print(os.getpid(), file=sys.__stderr__, flush=True)
        signal.alarm(30)
        if os.environ.get("RESUME_WRITER"):
            signal.sigwait([signal.SIGUSR1])
        else:
            signal.pause()
sys.addaudithook(audit)
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name='__main__')
""")
        (self.root / "python3").write_text('#!/bin/sh\nshift\nexec ' + shlex.quote(sys.executable)
                                            + ' -I pause.py "$@"\n')

    def interrupt(self, sig, *, group=False, rpc=False, child_only=False):
        args = LOG.copy()
        args[args.index("sample")] = "interrupted"
        with subprocess.Popen(
            [*ENTRY, *(["--rpc"] if rpc else args)], cwd=self.root, env=self.env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
        ) as parent:
            try:
                if rpc:
                    parent.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "mutate",
                                        "params": {"command": "log", "argv": args[1:]}}).encode())
                parent.stdin.close()
                parent.stdin = None
                self.assertTrue(select.select([parent.stderr], [], [], 20)[0])
                child = int(parent.stderr.readline())
                if child_only:
                    os.kill(child, sig)
                elif group:
                    os.killpg(parent.pid, sig)
                else:
                    parent.send_signal(sig)
                if sig == signal.SIGKILL:
                    self.assertEqual(parent.wait(timeout=10), -sig)
                    os.kill(child, signal.SIGUSR1)
                parent.communicate(timeout=15)
                self.assertEqual(parent.returncode, -sig if sig == signal.SIGKILL else 128 + sig)
            finally:
                if parent.returncode is None:
                    os.killpg(parent.pid, signal.SIGKILL)
        with (self.root / "ledger.jsonl.lock").open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_interrupt_during_append(self):
        self.assertEqual(self.invoke(ENTRY, LOG, 1)[0], 0)
        before = self.ledger.read_bytes()
        self.pause_writer()
        for group in (False, True):
            for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
                with self.subTest(sig=sig, group=group):
                    self.interrupt(sig, group=group)
                    self.assertEqual(self.ledger.read_bytes(), before)
                    self.assertEqual(self.invoke([sys.executable, "-I", SCRIPT],
                                                 ["history", "--ledger", self.ledger.name], 0)[0], 0)

    def test_realtime_exit_status(self):
        if hasattr(signal, "SIGRTMIN"):
            self.pause_writer()
            for sig in (signal.SIGRTMIN, signal.SIGRTMIN + 1, signal.SIGRTMAX):
                for rpc in (False, True):
                    with self.subTest(sig=sig, rpc=rpc):
                        self.interrupt(sig, rpc=rpc, child_only=True)
                        self.assertFalse(self.ledger.exists())

    def test_parent_only_sigkill_can_commit(self):
        self.env["RESUME_WRITER"] = "1"
        self.pause_writer()
        for rpc in (False, True):
            with self.subTest(rpc=rpc):
                self.ledger.unlink(missing_ok=True)
                self.interrupt(signal.SIGKILL, rpc=rpc)
                self.assertEqual(json.loads(self.ledger.read_bytes())["ref"], "interrupted")


if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0]])
