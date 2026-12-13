"""Exercise an explicit Node or native entry with only disposable state."""

import json
import os
from pathlib import Path
import select
import shlex
import signal
import subprocess
import sys
import tempfile
import unittest


ENGINE = Path(__file__).resolve().parents[1]
SCRIPT = ENGINE.parent / "skills/agent-orchestration/scripts/orch.py"
ENTRY = sys.argv[1:]
LOG = ["log", "--ledger", "ledger.jsonl", "--ref", "sample", "--complexity", "standard",
       "--risk", "low", "--provider", "codex", "--model", "gpt-6.2-sol", "--effort", "low"]


class BridgeChecks(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.ledger = self.root / "ledger.jsonl"
        self.calls = self.root / "calls"
        self.env = {"HOME": temp.name, "PATH": temp.name + os.pathsep + os.environ["PATH"], "LANG": "C.UTF-8"}
        shim = self.root / "python3"
        shim.write_text('#!/bin/sh\necho "$1" >> calls\nexec ' + shlex.quote(sys.executable) + ' "$@"\n')
        shim.chmod(0o700)

    def invoke(self, entry, args, children, data=b""):
        self.calls.write_bytes(b"")
        result = subprocess.run([*entry, *args], input=data, capture_output=True, timeout=30,
                                cwd=self.root, env=self.env)
        self.assertEqual(self.calls.read_text().splitlines(), ["-I"] * children, result.stderr)
        return result.returncode, result.stdout, result.stderr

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

    def test_interrupt_during_append(self):
        self.assertEqual(self.invoke(ENTRY, LOG, 1)[0], 0)
        before = self.ledger.read_bytes()
        # Stop just before the real append, while the dispatcher holds the writer lock.
        (self.root / "pause.py").write_text("""
import runpy, signal, sys
def audit(event, args):
    if event == 'open' and str(args[0]).endswith('ledger.jsonl') and args[1] == 'a+':
        print('locked', flush=True)
        signal.alarm(30)
        signal.pause()
sys.addaudithook(audit)
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name='__main__')
""")
        (self.root / "python3").write_text('#!/bin/sh\nshift\nexec ' + shlex.quote(sys.executable)
                                            + ' -I pause.py "$@"\n')
        interrupted = [*LOG]
        interrupted[interrupted.index("sample")] = "interrupted"
        for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            with self.subTest(sig=sig), subprocess.Popen(
                [*ENTRY, *interrupted], cwd=self.root, env=self.env,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
            ) as parent:
                try:
                    self.assertTrue(select.select([parent.stdout], [], [], 20)[0])
                    self.assertEqual(parent.stdout.readline(), b"locked\n")
                    parent.send_signal(sig)
                    parent.communicate(timeout=15)
                    self.assertEqual(parent.returncode, 128 + sig)
                    self.assertEqual(self.ledger.read_bytes(), before)
                finally:
                    if parent.returncode is None:
                        os.killpg(parent.pid, signal.SIGKILL)


if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0]])
