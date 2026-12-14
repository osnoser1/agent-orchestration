"""Compare the offline projection with the JSONL backend on disposable snapshots."""

import base64
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tests._isolation import isolate_module
from tests._orch_test_support import orch

import orch_store

setUpModule = isolate_module
ledger = orch._ledger
ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures/projection"
NODE = ROOT / "engine/node_modules/.bin/node"
RAW = "org/repo#7"
IDENTITIES = ["quota", "decision", "usage", "missing"]
KEYS = ["first", "ignored", "first", "snow☃", "absent"]


def snapshot(path):
    through = "0000000000000001"
    Path(path + ".rollup").write_text(json.dumps(dict(version=1, through=through, sources={})))
    Path(path + ".archive-" + through).write_text('{"ref":"hidden"}')
    Path(path + ".rollup-" + through).write_bytes((FIXTURE / "rollup.jsonl").read_bytes())
    Path(path + ".archive-0000000000000002").write_bytes((FIXTURE / "archive.jsonl").read_bytes().replace(b"\n", b"\r\n"))
    Path(path).write_bytes((FIXTURE / "active.jsonl").read_bytes().rstrip(b"\n"))
    Path(path + ".usage.jsonl").write_bytes((FIXTURE / "usage.jsonl").read_bytes())


def sources(path):
    for stream, name in (("decision", path), ("usage", path + ".usage.jsonl")):
        for source in [*ledger._ledger_archives(name), name]:
            if not Path(source).exists():
                continue
            yield dict(stream=stream, data=base64.b64encode(Path(source).read_bytes()).decode())


def oracle(binary):
    return [binary] if binary else [NODE, ROOT / "engine/tooling/projection-parity.ts"]


def project(path, refs, collision=False, *, binary=None):
    request = dict(sources=list(sources(path)) if path else [], refs=refs, raw=RAW, role="implementer", repo="new",
                   keys=KEYS, identities=IDENTITIES, collision=collision, hasOrderFile=bool(path and Path(path + ".order").exists()))
    result = subprocess.run(oracle(binary), input=json.dumps(request), text=True, capture_output=True, check=True)
    return json.loads(result.stdout)


@unittest.skipUnless(NODE.exists() or os.environ.get("PROJECTION_NATIVE"), "requires engine dependencies or native projection")
class TestProjection(unittest.TestCase):
    binary = None

    @classmethod
    def setUpClass(cls):
        if os.environ.get("PROJECTION_NATIVE") == "1":
            scratch = TemporaryDirectory()
            cls.addClassCleanup(scratch.cleanup)
            cls.binary = Path(scratch.name) / "projection"
            subprocess.run([ROOT / "engine/node_modules/.bin/scriptc", "build", "tooling/projection-parity.ts",
                            "--node-islands", "off", "--strip", "--no-keep-llvm", "-o", cls.binary],
                           cwd=ROOT / "engine", check=True)

    def setUp(self):
        self.path = str(Path(self.enterContext(TemporaryDirectory())) / "ledger")
        snapshot(self.path)
        self.store = ledger.backend(self.path)

    def test_long_internal_runs(self):
        result = subprocess.run([*oracle(self.binary), "--long-refs"], text=True, capture_output=True, check=True, timeout=10)
        timings = json.loads(result.stdout)
        self.assertEqual(len(timings), 4)
        self.assertLess(max(timings), 1000)

    def test_attempt_order_prefix(self):
        path = self.path + ".attempts"
        Path(path).write_bytes((FIXTURE / "attempts.jsonl").read_bytes())
        store = ledger.backend(path)
        for sidecar in ("", ".order", ".usage.jsonl"):
            with self.subTest(sidecar=sidecar):
                if sidecar:
                    Path(path + sidecar).touch()
                result = project(path, ["org-repo#7"], binary=self.binary)
                self.assertEqual(result["attempts"], [row for _, row in store.iter_entries(strict=True)])
                self.assertEqual(result["decisions"], [row for _, row in store.iter_decisions()])
                self.assertEqual(result["refs"][0], [[pos, row] for pos, row in store.query_ref("org-repo#7")])
                if sidecar:
                    Path(path + sidecar).unlink()

    def test_empty_snapshot(self):
        result = project(None, [None, RAW], binary=self.binary)
        self.assertEqual(result["backend"], "sqlite")
        self.assertEqual(result["refs"], [[], []])
        self.assertEqual(result["attempts"], [])
        self.assertEqual(result["decisions"], [])
        self.assertEqual(result["identities"], [False] * len(IDENTITIES))
        self.assertEqual(result["usage"]["total"], 0)
        self.assertEqual(result["usage"]["recorded"], [])

    def test_unsupported_object_keys(self):
        for key in ("\ud800", "a\0b"):
            with self.subTest(key=repr(key)):
                row = dict(ref=RAW, nested=[{key: "value"}])
                Path(self.path).write_text(json.dumps(row))
                self.assertEqual(list(self.store.query_ref("org-repo#7"))[-1][1], row)
                result = project(self.path, ["org-repo#7"], binary=self.binary)
                self.assertEqual(result["backend"], "scanner")
                self.assertEqual(result["reason"], "Unsupported string")

    def test_decisions(self):
        refs = [None, RAW, "org-repo#7", "a-b", "item", "", "0123456789" * 6 + "0123", "hidden"]
        result = project(self.path, refs, binary=self.binary)
        self.assertEqual(result["backend"], "sqlite")
        for key, actual in zip(refs, result["refs"], strict=True):
            self.assertEqual(actual, [[pos, row] for pos, row in self.store.query_ref(key)])
        for aliases in ({"old": "new"}, {}, {"other": "new"}, {"old": "new", "new": "elsewhere"}):
            args = self.path, "new", RAW, "implementer", aliases
            expected = ledger._ledger_attempt(*args, strict=True)
            with patch.object(ledger, "backend", return_value=self.store), patch.object(
                self.store, "iter_entries", return_value=enumerate(result["attempts"])
            ):
                self.assertEqual(ledger._ledger_attempt(*args, strict=True), expected)
        self.assertEqual(result["decisions"], [row for _, row in self.store.iter_decisions() if row.get("ref") == RAW])
        self.check_latest(result["decisions"])

    def test_legacy_labels(self):
        labels = ["", "  ", "/a/b/", "~/a/b", "./legacy/b", "../b", "C:\\dir\\file", "path/to/file",
                  "  #1...::@ ", "a" * 63 + "---b", "🧪", "\x1c./ab/c\x85", "owner/repo#2", "owner-repo#2",
                  "a--b", "PR #123 - fix", "a:#._---b", "a-!?--b", "--a---", "-!?-", "x---y! - z"]
        labels.extend("a" * n + suffix for n in (62, 63, 64) for suffix in ("--b", "-!b", "---"))
        Path(self.path).write_text("\r".join(json.dumps(dict(ref=ref)) for ref in labels))
        keys = list(dict.fromkeys(map(ledger._ledger_ref_key, labels)))
        result = project(self.path, keys, binary=self.binary)
        for key, actual in zip(keys, result["refs"], strict=True):
            self.assertEqual(actual, [[pos, row] for pos, row in self.store.query_ref(key)])

    def check_latest(self, candidates):
        def prepare(status):
            with patch.object(self.store, "commit", side_effect=lambda _, select, **kw: select()):
                return self.store.append_decision(dict(ref=RAW, event="note", status=status), dedup_keys=("ref",),
                                                  latest_field="status", dedup_events=("custom",), companion={"event": "pair"})
        for status in ("one", "two"):
            expected = prepare(status)
            with patch.object(self.store, "iter_decisions", return_value=enumerate(candidates)):
                self.assertEqual(prepare(status), expected)

    def test_usage(self):
        rows = [row for _, row in self.store.iter_entries(strict=True) if row.get("event") == "usage"]
        recorded = {row.get("run_key") for row in rows}
        identities = [self.store.has_idempotency_key(key) for key in IDENTITIES]
        entries = [(dict(run_key=key, role="unknown", idempotency_key=identity), mapped)
                   for key, identity, mapped in [("first", "", False), ("a", "quota", False), ("b", "", True),
                                                 ("b", "", False), ("c", "missing", False)]]
        for collision in (False, True):
            result = project(self.path, [], collision, binary=self.binary)
            self.assertEqual(result["identities"], identities)
            usage = result["usage"]
            self.assertEqual(usage["total"], len(rows))
            self.assertEqual(usage["recorded"], [key for key in dict.fromkeys(KEYS) if key in recorded])
            self.assertEqual(usage["identities"], [key for key, seen in zip(IDENTITIES, identities, strict=True) if seen])
            for limit in range(len(rows), len(rows) + 3):
                expected = orch_store._usage_batch(entries, recorded, limit - len(rows), "now", self.store.has_idempotency_key)
                actual = orch_store._usage_batch(entries, usage["recorded"], limit - usage["total"], "now",
                                                 usage["identities"].__contains__)
                self.assertEqual(actual, expected)

    def test_invalid_utf8(self):
        Path(self.path).write_bytes(b'{"ref":"a"}\n\xff')
        with self.assertRaises(UnicodeError):
            list(self.store.query_ref("a"))
        self.assertEqual(project(self.path, ["a"], binary=self.binary)["backend"], "scanner")
