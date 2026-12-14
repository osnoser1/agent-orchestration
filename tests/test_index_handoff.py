"""Differential storage tests through the same private entry as the installed command."""

from contextlib import redirect_stderr
import io
import os
from pathlib import Path
import select
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tests._isolation import isolate_module
from tests._orch_test_support import orch, REPO_ROOT
from tools.performance import export_base, ENTRY

setUpModule = isolate_module
ledger = orch._ledger
index = orch._sibling_module("orch_projection")
BINARY = os.environ.get("ORCH_BIN")
BASE = "84bf832b1691a8b70328ddc67e1972a7232c2dac"


def decision(key):
    return dict(event="select", ref=key, repo="old", idempotency_key=key)


def usage(key):
    return dict(event="usage", role="unknown", run_key=key, idempotency_key="usage-"+key), False


class Fixture(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.path = self.root / "ledger"
        self.enterContext(patch.dict(os.environ, AO_ENGINE="ts", AO_NATIVE="", AO_LEDGER_INDEX="1",
                                     XDG_CACHE_HOME=str(self.root / "cache"), XDG_STATE_HOME=str(self.root / "state")))
        self.assets = self.root / "assets.yaml"
        self.assets.write_text("preferences: {}\n")
        self.args = SimpleNamespace(assets=str(self.assets))

    def session(self, layout="single"):
        self.assets.write_text(f"preferences:\n  ledger:\n    layout: {layout}\n")
        return ledger.command_settings(orch, self.args, native_entry=BINARY)


class Handoff(Fixture):
    def test_node_read_oracle(self):
        if not orch._check_module.source_available():
            self.skipTest("requires pinned Node")
        self.path.write_bytes(b'bad\n{"ref":"./a","event":"select"}\n{"ref":"a","event":"complete"}\n')
        expected = list(ledger.backend(self.path).query_ref("a"))
        with patch.dict(os.environ, AO_NATIVE="0"), self.session():
            store = ledger.backend(self.path)
            self.assertEqual(list(store.query_ref("a")), expected)
            self.assertEqual(store.projection().hits, 1)

    @unittest.skipUnless(BINARY, "requires native build")
    def test_rollback(self):
        store = ledger.backend(self.path)
        store.append_decision(decision("old"))
        with self.session():
            active = ledger.backend(self.path)
            self.assertEqual(list(active.query_ref("old")), list(store.query_ref("old")))
            self.assertEqual(active.projection().hits, 1)

        def cache():
            return {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in self.root.rglob("*")
                    if p.is_file() and ("cache" in p.parts or ".sqlite" in p.name)}

        before = cache()
        self.assertTrue(before)
        for i, override in enumerate((dict(AO_LEDGER_INDEX="0"), dict(AO_ENGINE="python"))):
            with patch.dict(os.environ, **override), self.session(), patch.object(index, "Wire", side_effect=AssertionError):
                disabled = ledger.backend(self.path)
                self.assertTrue(disabled.append_decision(decision(str(i))))
                self.assertEqual(len(list(disabled.query_ref(str(i)))), 1)
                self.assertEqual(cache(), before)
        with self.session():
            active = ledger.backend(self.path)
            self.assertEqual(len(list(active.query_ref("1"))), 1)
            self.assertEqual(active.projection().scanned, 2)


@unittest.skipUnless(BINARY, "requires native build")
class NativeWrites(Fixture):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(ledger, "WRITES_ENABLED", True))

    def test_trace(self):
        def trace(path):
            store = ledger.backend(path)
            result = [store.append_decision(decision("a"))]
            for value in ("x", "x", "y"):
                result.append(store.append_decision(dict(event="complete", repo="old", ref="a", model=value),
                                                    dedup_keys=("ref", "event"), latest_field="model",
                                                    companion=dict(event="gate", ref="a")))
            result.append(store.append_usage([usage("a"), usage("a"), usage("b")], 1, "t"))
            result.append(store.append_usage([usage("a"), usage("c")], 2, "t"))
            result.append(list(store.query_ref("a")))
            for aliases in ({"old": "app"}, {}):
                result.append(ledger._ledger_attempt(path, "app", "a", "implementer", aliases))
            return result, [p.read_bytes() for p in (path, Path(store.usage), Path(store.order))]

        with patch("uuid.uuid4", return_value=SimpleNamespace(hex="a"*32)):
            with ledger.ledger_settings(layout="split"):
                expected = trace(self.root / "scan")
            with self.session("split"):
                self.assertEqual(trace(self.path), expected)
                projection = ledger.backend(self.path).projection()
                self.assertEqual(projection.hits, 9, projection.warning)

    def test_finish_and_append_errors_never_retry(self):
        with self.session(), redirect_stderr(io.StringIO()):
            store = ledger.backend(self.path)
            original = index.Wire.send

            def disconnect(wire, op, **fields):
                if op == "finish":
                    raise BrokenPipeError
                original(wire, op, **fields)

            with patch.object(index.Wire, "send", disconnect):
                self.assertTrue(store.append_decision(decision("one")))
            self.assertIsNotNone(store.projection().warning)
        with self.session(), redirect_stderr(io.StringIO()):
            store = ledger.backend(self.path)
            self.assertFalse(store.append_decision(decision("one")))
            self.assertEqual(store.projection().scanned, 1)
            with patch.object(store, "_write", side_effect=OSError("uncertain")) as write:
                with self.assertRaisesRegex(OSError, "uncertain"):
                    store.append_decision(decision("two"))
                write.assert_called_once()
            self.assertEqual(len(list(store.iter_entries(strict=True))), 1)

    def test_corrupt_reply_falls_back_before_append(self):
        self.path.write_text('{"event":"select","ref":"a"}\n')
        original = index.Wire.expect

        def invalid(wire, op):
            reply = original(wire, op)
            if op == "candidates":
                reply["rows"][0]["start"] = -1
            return reply

        with self.session(), patch.object(index.Wire, "expect", invalid), redirect_stderr(io.StringIO()):
            store = ledger.backend(self.path)
            self.assertFalse(store.append_decision(dict(event="select", ref="a"), dedup_keys=("event", "ref")))
            self.assertEqual(store.projection().hits, 0)
            self.assertEqual(len(list(store.iter_entries(strict=True))), 1)

    def test_bad_cache_no_mutation_and_locked_scan_accounting(self):
        self.path.write_text('{"event":"select","ref":"a"}\n')
        cache = self.root / "cache"
        cache.mkdir(mode=0o700)
        (cache / "agent-orchestration").symlink_to(self.root)
        with self.session(), patch.object(index, "Wire", side_effect=AssertionError), redirect_stderr(io.StringIO()):
            settings = ledger.backend(self.path).settings()
            with ledger.ledger_settings(index=settings.index, optimistic_attempts=0):
                store = ledger.backend(self.path)
                self.assertTrue(store.append_decision(dict(event="select", ref="b"), dedup_keys=("event", "ref")))
                self.assertEqual(store.projection().fallback_rows, 1)
                self.assertGreater(store.projection().fallback_bytes, 0)
                self.assertFalse((self.root / "ledger.lock.sqlite").exists())

    def test_mixed_processes(self):
        if subprocess.run(["git", "cat-file", "-e", BASE], cwd=REPO_ROOT, capture_output=True).returncode:
            if BINARY:
                self.fail(f"mixed-process gate requires base commit {BASE}; fetch it and rerun")
            self.skipTest("requires base history")
        export_base(REPO_ROOT, BASE, self.root)
        alias = self.root / "alias"
        alias.symlink_to(self.path)
        script = """
import sys
sys.path.insert(0, sys.argv[1])
import orch
s = orch._ledger.backend(sys.argv[2])
def barrier(frame, event, result):
    if event == "return" and frame.f_code is type(s).has_idempotency_key.__code__:
        sys.setprofile(None)
        print("prepared", flush=True)
        if input() != "continue":
            raise RuntimeError("lost barrier")
if len(sys.argv) == 5:
    sys.setprofile(barrier)
print(s.append_decision(dict(event="select", ref=sys.argv[3], idempotency_key=sys.argv[3])))
"""
        command = [sys.executable, "-I", "-c", script, (self.root / ENTRY).parent, alias]

        def old(key):
            result = subprocess.run([*command, key],
                                    capture_output=True, text=True, check=True, timeout=10)
            return result.stdout.strip()

        self.assertEqual(old("old"), "True")
        with self.session("split"), redirect_stderr(io.StringIO()):
            store = ledger.backend(self.path)
            self.assertFalse(store.append_decision(decision("old")))
            self.assertTrue(store.append_decision(decision("new")))
            self.assertEqual(old("new"), "False")
            self.assertEqual(old("next"), "True")
            self.assertFalse(store.append_decision(decision("next")))
            with subprocess.Popen([*command, "race", "wait"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True) as child:
                try:
                    self.assertTrue(select.select([child.stdout], [], [], 10)[0])
                    self.assertEqual(child.stdout.readline().strip(), "prepared")
                    self.assertTrue(store.append_decision(decision("race")))
                    result, errors = child.communicate("continue\n", timeout=10)
                    self.assertEqual((child.returncode, result.strip()), (0, "False"), errors)
                finally:
                    if child.poll() is None:
                        child.kill()
                        child.wait()
            self.assertEqual(store.projection().hits, 4, store.projection().warning)
            self.assertEqual([r["ref"] for _, r in store.iter_entries(strict=True)], ["old", "new", "next", "race"])
