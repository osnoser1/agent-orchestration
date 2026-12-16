"""Durable daemon worker: what keyed mutations sync, and what a same-key retry syncs again.

TRACER logs each fsync by inode. While $HOME/failing exists, it fails the fsync of the files that file names.
"""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

from tests._isolation import isolate_module

setUpModule = isolate_module
BRIDGE = Path(__file__).resolve().parents[1] / "engine/bridge.py"
TRACER = """
import os, runpy, sys
real = os.fsync
def fsync(fd):
    stat = os.fstat(fd)
    flag = os.path.join(os.environ["HOME"], "failing")
    names = open(flag).read().split() if os.path.exists(flag) else []
    bad = any(os.path.exists(name) and os.path.samestat(os.stat(name), stat) for name in names)
    with open(os.path.join(os.environ["HOME"], "fsync.log"), "a") as log:
        log.write(f"{stat.st_dev} {stat.st_ino} {'fail' if bad else 'ok'}\\n")
    if bad:
        raise OSError(5, "forced")
    real(fd)
os.fsync = fsync
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""
SYNC_ERROR = "action: restore storage access and retry with the same idempotency key"
MAIN_ERROR = "Command could not complete; check inputs and local state"


class DurableWorker(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="ao-durable-"))
        self.addCleanup(shutil.rmtree, self.home)
        (self.home / "tracer.py").write_text(TRACER)
        self.ledger = self.home / "led/ledger"
        self.ledger.parent.mkdir()
        self.assets("")
        self.env = {**os.environ, "HOME": str(self.home), "AO_NO_DAEMON": "1",
                    "AGENT_ORCHESTRATION_ASSETS": str(self.home / "assets.yaml")}

    def assets(self, text):
        (self.home / "assets.yaml").write_text(text)

    def run_bridge(self, data, *args):
        proc = subprocess.run([sys.executable, "-I", str(self.home / "tracer.py"), str(BRIDGE), *args], input=data,
                              cwd=self.home, env=self.env, capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return [json.loads(line) for line in proc.stdout.splitlines()]

    def serve(self, *requests, durable=True):
        """Send one group on the durable framing, or main's framing with durability off."""
        lines = "".join(f"null\t{request}\n" for request in requests)
        return self.run_bridge(f"{len(requests)}\t{lines}" if durable else lines, "--serve", *(["--durable"] * durable))

    def local(self, request):
        return self.run_bridge(request)[0]

    def request(self, command, *argv, method="mutate"):
        return json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": {"command": command, "argv": list(argv)}})

    def log(self, ref, key=None, ledger=None):
        argv = ["--ledger", str(ledger or self.ledger), "--ref", ref, "--complexity", "standard", "--risk", "low",
                "--provider", "codex", "--model", "gpt-6.2-sol", "--effort", "low"]
        return self.request("log", *argv, *(["--idempotency-key", key] if key else []))

    def fail_sync(self, *paths):
        (self.home / "failing").write_text("\n".join(map(str, paths)))

    def synced(self):
        log = self.home / "fsync.log"
        lines = log.read_text().split("\n") if log.exists() else []
        log.write_text("")
        return {(int(dev), int(ino)) for dev, ino, state in (line.split() for line in lines if line) if state == "ok"}

    def inode(self, path):
        stat = os.stat(path)
        return stat.st_dev, stat.st_ino

    def test_retry_after_migration_then_rotation_syncs_replaced_segment(self):
        request = self.log("a", "KA")
        self.fail_sync(self.ledger)
        self.assertIn("error", self.serve(request)[0])
        repo = json.loads(self.ledger.read_text())["repo"]
        self.assets(f"preferences:\n  ledger:\n    repo_aliases:\n      {repo}: renamed-repo\n")
        check = ("ledger-check", "--ledger", str(self.ledger))
        self.assertIn("migrated: 1", self.local(self.request(*check, "--migrate"))["result"]["stdout"])
        self.assets("preferences:\n  ledger:\n    rotate_bytes: 1\n")
        self.assertIn("rotated", self.local(self.request(*check))["result"]["stdout"])
        archive = next(self.ledger.parent.glob("ledger.archive-*"))
        self.assertEqual(json.loads(archive.read_text())["ref"], "a")
        self.fail_sync(archive)
        self.assertIn("error", self.serve(request)[0])
        self.fail_sync()
        self.synced()
        self.assertEqual(self.serve(request)[0]["result"]["status"], 0)
        self.assertLessEqual({self.inode(archive), self.inode(archive.parent)}, self.synced())
        archive.unlink()
        self.assertEqual(self.serve(request)[0]["result"]["status"], 0)

    def test_order_repair_without_reservation_requires_sync(self):
        order = Path(f"{self.ledger}.order")
        order.write_bytes(b"?")
        self.fail_sync(order)
        request = self.log("a", "KA")
        self.assertIn("error", self.serve(request)[0])
        self.assertEqual(order.read_bytes(), b"")
        self.fail_sync()
        self.assertEqual(self.serve(request)[0]["result"]["status"], 0)
        self.assertIn(self.inode(order), self.synced())

    def test_new_key_after_failed_parent_sync_retries_ancestors(self):
        ledger = self.home / "new/sub/ledger"
        self.fail_sync(ledger.parent.parent)
        self.assertIn("error", self.serve(self.log("a", "KA", ledger))[0])
        time.sleep(1.2)
        self.assertIn("error", self.serve(self.log("b", "KB", ledger))[0])
        self.fail_sync()
        self.assertEqual(self.serve(self.log("c", "KC", ledger))[0]["result"]["status"], 0)
        self.assertIn(self.inode(ledger.parent.parent), self.synced())

    def test_dup_failure_keeps_ledger_obligation(self):
        tracer = self.home / "tracer.py"
        tracer.write_text(TRACER.replace("os.fsync = fsync", """os.fsync = fsync
dup = os.dup
def fail(fd):
    ledger = os.path.join(os.environ["HOME"], "led/ledger")
    if os.path.exists(ledger) and os.path.samestat(os.stat(ledger), os.fstat(fd)):
        raise OSError(24, "forced")
    return dup(fd)
os.dup = fail"""))
        request = self.log("a", "KA")
        self.assertIn("error", self.serve(request)[0])
        tracer.write_text(TRACER)
        self.fail_sync(self.ledger)
        self.assertIn("error", self.serve(request)[0])
        self.fail_sync()
        self.assertEqual(self.serve(request)[0]["result"]["status"], 0)
        self.assertIn(self.inode(self.ledger), self.synced())
        self.assertEqual(len(self.ledger.read_text().splitlines()), 1)

    def test_upgrade_replay_syncs_legacy_ledger(self):
        request = self.log("a", "KA")
        original = self.serve(request, durable=False)[0]
        self.assertEqual(original["result"]["status"], 0)
        before = self.ledger.read_bytes()
        self.synced()
        self.fail_sync(self.ledger)
        self.assertIn("action:", self.serve(request)[0]["error"]["message"])
        self.fail_sync()
        self.assertEqual(self.serve(request)[0], original)
        self.assertLessEqual({self.inode(self.ledger), self.inode(self.ledger.parent)}, self.synced())
        self.assertEqual(self.ledger.read_bytes(), before)
        self.ledger.unlink()
        self.assertIn("action:", self.serve(request)[0]["error"]["message"])

    def test_off_keyed_write_does_not_prepare_a_group_context(self):
        tracer = TRACER.replace("os.fsync = fsync", """os.fsync = fsync
def observe(frame, event, arg):
    if event == "call" and frame.f_code.co_name == "__init__" and frame.f_back.f_code.co_name == "execute":
        if frame.f_back.f_code.co_filename.endswith("orch_idempotency.py") and "self" in frame.f_locals:
            with open(os.path.join(os.environ["HOME"], "contexts"), "a") as log:
                print(type(frame.f_locals["self"]).__name__, file=log)
sys.setprofile(observe)""")
        (self.home / "tracer.py").write_text(tracer)
        self.assertEqual(self.serve(self.log("a", "KA"), durable=False)[0]["result"]["status"], 0)
        self.assertFalse((self.home / "contexts").exists())

    def test_downgrade_replay_returns_result_without_sync(self):
        request = self.log("a", "KA")
        original = self.serve(request)[0]
        self.assertEqual(original["result"]["status"], 0)
        self.synced()
        self.fail_sync(self.ledger)
        self.assertEqual(self.serve(request, durable=False)[0], original)
        self.assertEqual((self.home / "fsync.log").read_text(), "")

    def test_retry_after_rotation_syncs_the_rotated_row_and_replays_everywhere(self):
        self.assets("preferences:\n  ledger:\n    rotate_bytes: 1\n")
        self.fail_sync(self.ledger)
        self.assertEqual(self.serve(self.log("r1", "K1"))[0]["error"]["message"], SYNC_ERROR)
        self.assertEqual(self.local(self.log("r1", "K1"))["error"]["message"], MAIN_ERROR)
        row = self.inode(self.ledger)
        (self.home / "failing").unlink()
        self.assertEqual(self.serve(self.log("r2", "K2"))[0]["result"]["status"], 0)
        self.assertNotEqual(self.inode(self.ledger), row)
        self.synced()
        self.assertEqual(self.serve(self.log("r1", "K1"))[0]["result"]["status"], 0)
        self.assertIn(row, self.synced())
        self.assertIn("rotated", self.local(self.request("ledger-check", "--ledger", str(self.ledger)))["result"]["stdout"])
        self.assertFalse(self.ledger.exists())
        replies = [self.local(self.log("r1", "K1")), self.serve(self.log("r1", "K1"), durable=False)[0],
                   self.serve(self.log("r1", "K1"))[0]]
        self.assertEqual([reply["result"]["status"] for reply in replies], [0, 0, 0])
        self.assertIn(row, self.synced())
        for segment in self.ledger.parent.glob("ledger.archive-*"):
            segment.unlink()
        self.assertEqual(self.local(self.log("r1", "K1"))["result"]["status"], 0)

    def test_migrate_and_rotation_sync_the_ledger_and_its_folder(self):
        for ref in ("a", "b"):
            self.local(self.log(ref))
        repo = json.loads(self.ledger.read_text().splitlines()[0])["repo"]
        self.assets(f"preferences:\n  ledger:\n    repo_aliases:\n      {repo}: renamed-repo\n")
        self.synced()
        reply = self.serve(self.request("ledger-check", "--ledger", str(self.ledger), "--migrate", "--idempotency-key", "KM"))
        self.assertIn("migrated: 2 row(s)", reply[0]["result"]["stdout"])
        self.assertLessEqual({self.inode(self.ledger), self.inode(self.ledger.parent)}, self.synced())
        self.assets("preferences:\n  ledger:\n    rotate_bytes: 1\n")
        reply = self.serve(self.request("ledger-check", "--ledger", str(self.ledger), "--idempotency-key", "KR"))
        self.assertIn("rotated", reply[0]["result"]["stdout"])
        self.assertIn(self.inode(self.ledger.parent), self.synced())

    def test_new_folders_sync_their_parents_up_to_an_existing_one(self):
        """A retry after the folders age past a new group's start syncs them because the receipt names them."""
        (self.home / "cfg").mkdir()
        self.env["AGENT_ORCHESTRATION_ASSETS"] = str(self.home / "cfg/assets.yaml")
        (self.home / "cfg/assets.yaml").write_text("")
        ledger = self.home / "new/sub/ledger"
        self.assertEqual(self.serve(self.log("x", "KD", ledger))[0]["result"]["status"], 0)
        folders = [ledger.parent, ledger.parent.parent, self.home, self.home / "cfg/.idempotency", self.home / "cfg",
                   self.home / ".local/state/agent-orchestration", self.home / ".local/state", self.home / ".local"]
        self.assertLessEqual({self.inode(folder) for folder in folders}, self.synced())
        time.sleep(1.1)
        self.assertEqual(self.local(self.log("x", "KD", ledger))["result"]["status"], 0)
        self.assertLessEqual({self.inode(folder) for folder in folders}, self.synced())

    def test_split_layout_syncs_the_ledger_order_file_and_receipt(self):
        self.assets("preferences:\n  ledger:\n    layout: split\n")
        self.assertEqual(self.serve(self.log("s", "KS"))[0]["result"]["status"], 0)
        receipts = list((self.home / ".idempotency").glob("*.json"))
        files = [self.ledger, Path(f"{self.ledger}.order"), *receipts]
        self.assertEqual(len(receipts), 1)
        self.assertLessEqual({self.inode(name) for name in files}, self.synced())

    def test_only_keyed_mutations_get_sync_errors(self):
        self.fail_sync(self.ledger)
        query = self.request("severity", method="query")
        keyed, unkeyed, mixed = self.serve(self.log("k", "K")), self.serve(self.log("u")), self.serve(f"[{query},{self.log('m', 'M')}]")
        self.assertEqual(keyed[0]["error"]["message"], SYNC_ERROR)
        self.assertEqual(unkeyed[0]["result"]["status"], 0)
        self.assertEqual(self.serve(query)[0]["result"]["status"], 0)
        self.assertEqual(mixed[0][0]["result"]["status"], 0)
        self.assertEqual(mixed[0][1]["error"]["message"], SYNC_ERROR)

    def test_durability_off_syncs_nothing_like_main(self):
        self.assertEqual(self.serve(self.log("o", "KO"), durable=False)[0]["result"]["status"], 0)
        written = [self.ledger, self.ledger.parent, *(self.home / ".idempotency").glob("*"), self.home / ".idempotency"]
        self.assertEqual({self.inode(name) for name in written} & self.synced(), set())

    def test_error_actions_name_the_next_step_only_with_durability_on(self):
        self.assertEqual(self.local(self.log("a", "KA"))["result"]["status"], 0)
        mismatch = self.log("b", "KA")
        self.assertEqual(self.local(mismatch)["error"]["message"], MAIN_ERROR)
        self.assertEqual(self.serve(mismatch, durable=False)[0]["error"]["message"], MAIN_ERROR)
        self.assertEqual(self.serve(mismatch)[0]["error"]["message"], MAIN_ERROR + "; action: reuse the original "
                         "command and arguments for this key or pass a new --idempotency-key")
        unknown = self.request("log", "--nope", "--idempotency-key", "KN")
        self.assertEqual(self.serve(unknown, durable=False)[0]["error"]["message"], "Invalid params")
        self.assertEqual(self.serve(unknown)[0]["error"]["message"],
                         "Invalid params; action: correct the command and its arguments, then retry")
        self.assertEqual(self.serve(self.request("log", "--nope"))[0]["error"]["message"], "Invalid params")


if __name__ == "__main__":
    unittest.main()
