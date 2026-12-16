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

from tests._isolation import isolate_module, run_cli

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


class BridgeCase(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="ao-durable-", suffix="-repo"))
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


class DurableWorker(BridgeCase):
    def test_external_unsynced_rotation_between_writers_preserves_first_pin(self):
        """Run ledger-check in a second installation with the pre-barrier rotation behavior."""
        cli = BRIDGE.parents[1] / "skills/agent-orchestration/scripts/orch.py"
        rotator = self.home / "rotate.py"
        rotator.write_text(f"""import os, runpy, sys
os.fsync = lambda fd: None
sys.argv = [{str(cli)!r}, 'ledger-check', '--ledger', {str(self.ledger)!r}]
runpy.run_path(sys.argv[0], run_name='__main__')
""")
        self.assets("preferences:\n  ledger:\n    rotate_bytes: 1\n")
        tracer = TRACER.replace("os.fsync = fsync", f"""os.fsync = fsync
def rotate(frame, event, arg):
    if event == 'return' and frame.f_code.co_name == 'execute' and frame.f_code.co_filename.endswith('orch_idempotency.py'):
        sys.setprofile(None)
        import subprocess
        result = subprocess.run([sys.executable, '-I', {str(rotator)!r}], capture_output=True, text=True, timeout=30)
        assert 'rotated' in result.stdout, result
sys.setprofile(rotate)""")
        (self.home / "tracer.py").write_text(tracer)
        replies = self.serve(self.log("a", "KA"), self.log("b", "KB"))
        archive = next(self.ledger.parent.glob("ledger.archive-*"))
        self.assertEqual([json.loads(p.read_text())["ref"] for p in (archive, self.ledger)], ["a", "b"])
        self.assertEqual([r["result"]["status"] for r in replies], [0, 0])
        self.assertLessEqual({self.inode(archive), self.inode(self.ledger)}, self.synced())

    def cli_result(self, request):
        params = json.loads(request)["params"]
        cli = BRIDGE.parents[1] / "skills/agent-orchestration/scripts/orch.py"
        return run_cli(self.home / "tracer.py", str(cli), params["command"], *params["argv"],
                       cwd=self.home, env=self.env, capture_output=True, text=True, timeout=30)

    def test_off_replay_with_unreadable_assets(self):
        request = self.log("a", "K1")
        first = self.local(request)
        self.assertEqual(first["result"]["status"], 0)
        self.synced()
        self.fail_sync(self.ledger)
        assets = self.home / "assets.yaml"
        for data in (b"\xff", b"- one\n- two\n", b"scalar\n", b"denied", None):
            if data is None:
                assets.unlink()
                assets.mkdir()
            else:
                assets.write_bytes(data)
                if data == b"denied":
                    assets.chmod(0)
            with self.subTest(data=data, route="rpc"):
                self.assertEqual(self.local(request), first)
            with self.subTest(data=data, route="cli"):
                proc = self.cli_result(request)
                self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (0, first["result"]["stdout"], ""))
        self.assertEqual((self.home / "fsync.log").read_text(), "")

    def failure_request(self):
        (self.home / "R").mkdir()
        return self.request("failure", "context length exceeded", "--ref", "item-1", "--role", "implementer",
                            "--repo", "R", "--ledger", str(self.ledger), "--now", "2026-12-16T00:00:00Z",
                            "--idempotency-key", "NL1")

    def nonlog_replay(self, *, local=False, legacy=False):
        request = self.failure_request()
        if local:
            self.assets("preferences:\n  daemon:\n    durability: on\n")
            initial = self.cli_result(request)
            self.assertEqual(initial.returncode, 0, initial.stdout + initial.stderr)
        else:
            first = self.serve(request, durable=False)[0]
            self.assertEqual(first["result"]["status"], 0)
        path = next((self.home / ".idempotency").glob("*.json"))
        receipt = json.loads(path.read_text())
        if legacy:
            path.write_text(json.dumps({k: receipt[k] for k in ("fingerprint", "result")}))
        else:
            self.assertEqual(receipt["ledger"], str(self.ledger.resolve()))
            self.assertIn(str(self.ledger.resolve()), receipt["streams"])
            self.assertIsInstance(receipt["files"], list)
        before = self.ledger.read_bytes()
        self.assets("preferences:\n  daemon:\n    durability: on\n")
        self.fail_sync(self.ledger)
        self.assertIn("error", self.serve(request)[0])
        self.fail_sync()
        for route in ("worker", "local", "cli"):
            with self.subTest(route=route):
                self.synced()
                if route == "cli":
                    proc = self.cli_result(request)
                    self.assertEqual((proc.returncode, proc.stdout), (0, receipt["result"]["stdout"]))
                else:
                    reply = self.serve(request)[0] if route == "worker" else self.local(request)
                    self.assertEqual(reply.get("result"), receipt["result"], reply)
                self.assertLessEqual({self.inode(self.ledger), self.inode(path)}, self.synced())
                self.assertEqual(before, self.ledger.read_bytes())

    def test_nonlog_off_receipt_replays_on(self):
        self.nonlog_replay()

    def test_nonlog_local_receipt_replays_on(self):
        self.nonlog_replay(local=True)

    def test_legacy_nonlog_syncs_current_stream_before_replay(self):
        self.nonlog_replay(legacy=True)

    def test_local_on_barrier_before_success(self):
        self.assets("preferences:\n  daemon:\n    durability: on\n")
        for route in ("cli", "rpc"):
            with self.subTest(route=route):
                request = self.log(route, route)
                self.fail_sync(self.ledger)
                if route == "cli":
                    proc = self.cli_result(request)
                    self.assertEqual(proc.returncode, 1, proc.stdout)
                    self.assertIn(SYNC_ERROR, proc.stdout)
                else:
                    self.assertIn(SYNC_ERROR, self.local(request)["error"]["message"])
                self.fail_sync()
                self.synced()
                self.assertEqual(self.local(request)["result"]["status"], 0)
                self.assertIn(self.inode(self.ledger), self.synced())

    def test_recorded_parent_replaced_by_link_blocks_replay(self):
        request = self.log("a", "KA")
        first = self.serve(request)[0]
        self.ledger.parent.rename(self.home / "original")
        other = self.home / "other"
        other.mkdir()
        self.ledger.parent.symlink_to(other, target_is_directory=True)
        self.local(self.log("b"))
        self.synced()
        self.assertIn("action: restore", self.serve(request)[0]["error"]["message"])
        self.assertNotIn(self.inode(self.ledger), self.synced())
        self.assertEqual(self.serve(request, durable=False)[0], first)

    def test_host_id_directory_is_synced_and_recorded(self):
        self.env.pop("AO_HOST_ID", None)
        self.env["XDG_STATE_HOME"] = str(self.home / "state")
        target = self.home / "state/agent-orchestration/host-id"
        request = self.log("a", "KA")
        self.fail_sync(target.parent)
        self.assertIn("error", self.serve(request)[0])
        receipt = next((self.home / ".idempotency").glob("*.json"))
        self.assertIn({"path": str(target.resolve()), "transient": False}, json.loads(receipt.read_text())["files"])
        self.assertIn("error", self.serve(request)[0])
        self.fail_sync()
        self.assertEqual(self.serve(request)[0]["result"]["status"], 0)

    def retarget(self, *, durable=False, legacy=False):
        original, other = self.home / "original", self.home / "other"
        self.ledger.symlink_to(original)
        request = self.log("a", "KA")
        first = self.serve(request, durable=durable)[0]
        self.assertEqual(first["result"]["status"], 0)
        if legacy:
            receipt = next((self.home / ".idempotency").glob("*.json"))
            data = json.loads(receipt.read_text())
            receipt.write_text(json.dumps({k: data[k] for k in ("fingerprint", "result")}))
        self.assertEqual(self.local(self.log("b", ledger=other))["result"]["status"], 0)
        self.ledger.unlink()
        self.ledger.symlink_to(other)
        self.assertEqual(json.loads(original.read_text())["ref"], "a")
        self.synced()
        self.fail_sync(other if legacy else original)
        self.assertEqual(self.serve(request, durable=False)[0], first)
        self.assertFalse(self.synced())
        self.assertIn("action:", self.serve(request)[0]["error"]["message"])
        self.fail_sync()
        self.synced()
        self.assertEqual(self.serve(request)[0], first)
        synced = self.synced()
        self.assertIn(self.inode(other if legacy else original), synced)
        self.assertNotIn(self.inode(original if legacy else other), synced)
        if not legacy:
            original.unlink()
            self.assertIn("action:", self.serve(request)[0]["error"]["message"])

    def test_retarget_off_receipt_uses_recorded_path(self):
        self.retarget()

    def test_retarget_on_receipt_uses_recorded_path(self):
        self.retarget(durable=True)

    def test_retarget_legacy_receipt_uses_current_path(self):
        self.retarget(legacy=True)

    def test_local_off_replay_without_sync(self):
        request = self.log("a", "KA")
        first = self.serve(request)[0]
        self.synced()
        self.fail_sync(self.ledger)
        with self.subTest(route="local rpc"):
            self.assertEqual(self.local(request), first)
        with self.subTest(route="cli"):
            cli = BRIDGE.parents[1] / "skills/agent-orchestration/scripts/orch.py"
            proc = run_cli(self.home / "tracer.py", str(cli), "log",
                                   *json.loads(request)["params"]["argv"], cwd=self.home, env=self.env,
                                  capture_output=True, text=True, timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(proc.stdout, first["result"]["stdout"])
        self.assertEqual((self.home / "fsync.log").read_text(), "")

    def node_fixture(self):
        node = BRIDGE.parent / "node_modules/.bin/node"
        if not node.is_file():
            self.skipTest("pinned engine Node is unavailable")
        engine = self.home / "engine"
        shutil.copytree(BRIDGE.parent / "src", engine / "src", ignore=shutil.ignore_patterns("regex-fixture-*"))
        shutil.copytree(BRIDGE.parent / "contracts", engine / "contracts")
        shutil.copyfile(BRIDGE.parent / "package.json", engine / "package.json")
        (self.home / "skills").symlink_to(BRIDGE.parents[1] / "skills", target_is_directory=True)
        (engine / "bridge.py").write_text(TRACER.split("sys.argv =")[0] + BRIDGE.read_text())
        return [str(node), str(engine / "src/cli.ts")]

    def test_node_on_direct_and_daemon_down_barriers(self):
        cli = self.node_fixture()
        self.assets("preferences:\n  daemon:\n    mode: on\n    durability: on\n")
        self.env["XDG_RUNTIME_DIR"] = str(self.home)
        self.fail_sync(self.ledger)
        for flag in ("1", "0"):
            with self.subTest(no_daemon=flag):
                request = self.log("node" + flag, "node" + flag)
                result = subprocess.run([*cli, "--rpc"], input=request, cwd=self.home, env=dict(self.env, AO_NO_DAEMON=flag),
                                        capture_output=True, text=True, timeout=30)
                self.assertIn(SYNC_ERROR, json.loads(result.stdout)["error"]["message"])
        self.assertEqual(len(self.ledger.read_text().splitlines()), 2)

    def test_node_rpc_and_cli_off_replay_without_sync(self):
        cli = self.node_fixture()
        self.assets("preferences:\n  daemon:\n    mode: on\n    durability: off\n")
        request = self.log("a", "KA")
        first = self.serve(request)[0]
        self.synced()
        self.fail_sync(self.ledger)
        for args in (["--rpc"], ["log", *json.loads(request)["params"]["argv"]]):
            with self.subTest(route=args[0]):
                result = subprocess.run([*cli, *args], cwd=self.home, env=self.env,
                                        input=request, capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                if args[0] == "--rpc":
                    self.assertEqual(json.loads(result.stdout), first)
                else:
                    self.assertEqual(result.stdout, first["result"]["stdout"])
                self.assertEqual((self.home / "fsync.log").read_text(), "")

    def test_reserved_replay_syncs_row_but_never_runs_twice(self):
        request = self.log("a", "KA")
        self.serve(request)
        receipt = next((self.home / ".idempotency").glob("*.json"))
        data = json.loads(receipt.read_text())
        receipt.write_text(json.dumps({k: data[k] for k in ("fingerprint", "ledger")}))
        self.synced()
        self.assertIn("inspect the interrupted", self.serve(request)[0]["error"]["message"])
        self.assertLessEqual({self.inode(receipt), self.inode(self.ledger)}, self.synced())
        self.assertEqual(len(self.ledger.read_text().splitlines()), 1)

    def test_missing_atomic_output_blocks_durable_replay(self):
        request = self.log("a", "KA")
        first = self.serve(request)[0]
        receipt = next((self.home / ".idempotency").glob("*.json"))
        state = self.home / "state"
        data = json.loads(receipt.read_text())
        data["files"] = [{"path": str(state), "transient": False}]
        receipt.write_text(json.dumps(data))
        self.assertIn(f"action: restore {state}", self.serve(request)[0]["error"]["message"])
        self.assertEqual(self.serve(request, durable=False)[0], first)
        state.write_text("restored")
        self.assertEqual(self.serve(request)[0], first)
        self.assertIn(self.inode(state), self.synced())

    def removed_by_design(self, keyed, remove, output):
        """F1 (#1016 r2): a later command removes this output by design, so a same-key retry returns the result."""
        self.assets("preferences:\n  daemon:\n    durability: on\n")
        first = self.cli_result(keyed)
        self.assertTrue(output.exists(), first.stdout + first.stderr)
        cleanup = remove()
        self.assertEqual(cleanup.returncode, 0, cleanup.stdout + cleanup.stderr)
        self.assertFalse(output.exists())
        self.synced()
        retry = self.cli_result(keyed)
        self.assertEqual((retry.returncode, retry.stdout), (first.returncode, first.stdout))
        self.assertIn(self.inode(next((self.home / ".idempotency").glob("*.json"))), self.synced())
        return first

    def test_removed_gate_index_replays_its_hold(self):
        (self.home / "AGENTS.md").write_text("## Orchestration\n- Repo-name: example\n- Prod: prod.example\n")
        for args in (["init", "-q"], ["remote", "add", "origin", "https://example.invalid/repo.git"],
                     ["-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-qm", "base"],
                     ["update-ref", "refs/remotes/origin/main", "HEAD"],
                     ["symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main"]):
            subprocess.run(["git", *args], cwd=self.home, env=self.env, check=True, capture_output=True)
        target = ("--target", "prod.example")
        first = self.removed_by_design(
            self.request("prod-check", *target, "--now", "2026-11-20T21:00:00Z", "--idempotency-key", "K1"),
            lambda: self.cli_result(self.request("prod-check", *target, "--landed", "--now", "2026-11-20T21:10:00Z")),
            self.home / "ledger.jsonl.gates.json")
        self.assertEqual(first.returncode, 3, first.stdout)

    def test_removed_tick_state_replays_its_result(self):
        threads = self.home / "plans/work.threads.json"
        threads.parent.mkdir()

        def snapshot(state):
            threads.write_text(json.dumps({"repo": "example", "threads": [
                {"id": "lead", "ref": "PR-4", "role": "orchestrator", "state": state}]}))

        def close():
            snapshot("closed")
            return self.cli_result(self.request("tick", str(threads), "--now", "2026-11-20T21:11:00Z"))

        snapshot("running")
        first = self.removed_by_design(
            self.request("tick", str(threads), "--now", "2026-11-20T21:00:02Z", "--idempotency-key", "T1"),
            close, self.home / "plans/work.tick.json")
        self.assertEqual((first.returncode, first.stdout), (0, "action: none\n"))

    @unittest.skipUnless(os.name == "posix", "flock")
    def test_replay_keeps_lock_through_order_receipt_and_folder(self):
        self.assets("preferences:\n  ledger:\n    layout: split\n")
        request = self.log("a", "KA")
        first = self.serve(request)[0]
        receipt = next((self.home / ".idempotency").glob("*.json"))
        order = Path(str(self.ledger) + ".order")
        self.synced()
        tracer = TRACER.replace("    real(fd)", f"""    import fcntl
    with open({str(self.ledger) + '.lock'!r}, 'rb') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            pass
        else:
            raise AssertionError('sync outside lock')
    real(fd)""")
        (self.home / "tracer.py").write_text(tracer)
        self.assertEqual(self.serve(request)[0], first)
        self.assertLessEqual({self.inode(p) for p in (self.ledger, self.ledger.parent, order, receipt)}, self.synced())

    @unittest.skipUnless(os.name == "posix", "RLIMIT_NOFILE")
    def test_low_limit_splits_frames_and_bounds_array_pins(self):
        tracer = TRACER.replace("os.fsync = fsync", """os.fsync = fsync
import resource
resource.setrlimit(resource.RLIMIT_NOFILE, (32, resource.getrlimit(resource.RLIMIT_NOFILE)[1]))
def observe(frame, event, arg):
    if event == 'call' and frame.f_code.co_name == 'sync' and frame.f_code.co_filename.endswith('orch_group.py'):
        with open(os.path.join(os.environ['HOME'], 'frames'), 'a') as output:
            print(len(frame.f_locals['self'].files), file=output)
sys.setprofile(observe)""")
        (self.home / "tracer.py").write_text(tracer)
        jobs = [self.log(str(i), str(i)) for i in range(40)]
        replies = self.serve(*jobs[:16])
        replies.extend(self.serve("[" + ",".join(jobs[16:]) + "]")[0])
        self.assertEqual([r["result"]["status"] for r in replies], [0] * 40)
        frames = [int(n) for n in (self.home / "frames").read_text().splitlines()]
        self.assertEqual(len(frames), 3)
        self.assertLessEqual(max(frames), 16)
        self.assertEqual(len(self.ledger.read_text().splitlines()), 40)

    def test_local_rotation_syncs_file_before_rename_then_folder(self):
        self.local(self.log("a"))
        self.assets("preferences:\n  ledger:\n    rotate_bytes: 1\n")
        check = self.request("ledger-check", "--ledger", str(self.ledger))
        self.fail_sync(self.ledger)
        self.assertNotIn("rotated", self.local(check)["result"]["stdout"])
        self.assertTrue(self.ledger.exists())
        self.fail_sync()
        self.synced()
        trace_replace = """
replace = os.replace
def record(source, target):
    replace(source, target)
    if ".archive-" in str(target):
        with open(os.path.join(os.environ["HOME"], "fsync.log"), "a") as log:
            print("rename", file=log)
os.replace = record
"""
        (self.home / "tracer.py").write_text(TRACER.replace("os.fsync = fsync", "os.fsync = fsync" + trace_replace))
        self.assertIn("rotated", self.local(check)["result"]["stdout"])
        archive = next(self.ledger.parent.glob("ledger.archive-*"))
        calls = (self.home / "fsync.log").read_text().splitlines()
        self.assertEqual(calls, ["%d %d ok" % self.inode(archive), "rename", "%d %d ok" % self.inode(archive.parent)])

    def test_replay_scans_active_archives_and_rollups(self):
        request = self.log("a", "KA")
        original = self.serve(request)[0]
        files = [self.ledger]
        for i, kind in enumerate(("rollup", "archive", "archive"), 1):
            path = Path(f"{self.ledger}.{kind}-{i:016d}")
            path.write_bytes(self.ledger.read_bytes())
            files.append(path)
        self.synced()
        self.assertEqual(self.serve(request)[0], original)
        self.assertLessEqual({self.inode(p) for p in files}, self.synced())

    def test_rotation_inside_group_keeps_both_segments_durable(self):
        self.assets("preferences:\n  ledger:\n    rotate_bytes: 1\n")
        replies = self.serve(self.log("a", "KA"), self.log("b", "KB"))
        self.assertEqual([r["result"]["status"] for r in replies], [0, 0])
        archive = next(self.ledger.parent.glob("ledger.archive-*"))
        calls = (self.home / "fsync.log").read_text().splitlines()
        self.assertEqual(calls.count("%s %s ok" % self.inode(archive)), 2)
        self.assertLessEqual({self.inode(p) for p in (archive, self.ledger, self.ledger.parent)}, self.synced())

    def test_local_on_replays_recorded_stream(self):
        self.assets("preferences:\n  daemon:\n    durability: on\n")
        request = self.log("a", "KA")
        first = self.serve(request, durable=False)[0]
        self.fail_sync(self.ledger)
        self.assertIn("action: restore", self.local(request)["error"]["message"])
        self.fail_sync()
        self.synced()
        self.assertEqual(self.local(request), first)
        self.assertIn(self.inode(self.ledger), self.synced())

    def test_deleted_folder_requires_restore(self):
        request = self.log("a", "KA")
        first = self.serve(request)[0]
        shutil.rmtree(self.ledger.parent)
        self.assertEqual(self.serve(request)[0]["error"]["message"], SYNC_ERROR)
        self.assertEqual(self.serve(request, durable=False)[0], first)

    def test_folder_chain_stops_at_root(self):
        self.fail_sync(self.home.parent)
        self.assertEqual(self.serve(self.log("a", "KA"))[0]["result"]["status"], 0)
        self.assertNotIn(self.inode(Path("/")), self.synced())

    def test_reuse_after_failed_sync(self):
        self.retry_with_fresh_active(kill=False)

    @unittest.skipUnless(os.name == "posix", "SIGKILL")
    def test_reuse_after_kill(self):
        self.retry_with_fresh_active(kill=True)

    def retry_with_fresh_active(self, *, kill):
        """Force the parked receipt to match the fresh active file even on filesystems without immediate reuse."""
        request = self.log("a", "KA")
        if kill:
            tracer = self.home / "tracer.py"
            tracer.write_text(TRACER.replace('raise OSError(5, "forced")', """import signal
        os.kill(os.getpid(), signal.SIGKILL)"""))
            self.fail_sync(self.ledger)
            proc = subprocess.run([sys.executable, "-I", str(tracer), str(BRIDGE), "--serve", "--durable"],
                                  input=f"1\tnull\t{request}\n", cwd=self.home, env=self.env,
                                  capture_output=True, text=True, timeout=30)
            self.assertEqual((proc.returncode, proc.stdout), (-9, ""))
            tracer.write_text(TRACER)
        else:
            self.fail_sync(self.ledger)
            self.assertIn("error", self.serve(request)[0])
        self.fail_sync()
        repo = json.loads(self.ledger.read_text())["repo"]
        self.assets(f"preferences:\n  ledger:\n    repo_aliases:\n      {repo}: renamed-repo\n")
        check = ("ledger-check", "--ledger", str(self.ledger))
        self.assertIn("migrated: 1", self.local(self.request(*check, "--migrate"))["result"]["stdout"])
        self.assets("preferences:\n  ledger:\n    rotate_bytes: 1\n")
        self.assertIn("rotated", self.local(self.request(*check))["result"]["stdout"])
        archive = next(self.ledger.parent.glob("ledger.archive-*"))
        self.assertEqual(json.loads(archive.read_text())["ref"], "a")
        self.assertEqual(self.local(self.log("b"))["result"]["status"], 0)
        path = next((self.home / ".idempotency").glob("*.json"))
        data = json.loads(path.read_text())
        for entry in data.get("sync", []):
            if entry[0] == str(self.ledger):
                entry[1:] = self.inode(self.ledger)
                path.write_text(json.dumps(data))
        self.synced()
        self.assertEqual(self.serve(request)[0]["result"]["status"], 0)
        self.assertLessEqual({self.inode(p) for p in (archive, self.ledger, self.ledger.parent, path)}, self.synced())

    def test_local_migration_inside_window_syncs_both_files(self):
        """Run an independent local bridge after the last append and before Group.sync executes."""
        self.local(self.log("seed"))
        repo = json.loads(self.ledger.read_text())["repo"]
        old = self.inode(self.ledger)
        self.assets(f"preferences:\n  ledger:\n    repo_aliases:\n      {repo}: renamed-repo\n")
        check = self.request("ledger-check", "--ledger", str(self.ledger), "--migrate")
        tracer = self.home / "worker.py"
        tracer.write_text(TRACER.replace("os.fsync = fsync", f"""os.fsync = fsync
def migrate(frame, event, arg):
    if event == "call" and frame.f_code.co_name == "sync" and frame.f_code.co_filename.endswith("orch_group.py"):
        sys.setprofile(None)
        import subprocess
        result = subprocess.run([sys.executable, "-I", {str(self.home / 'tracer.py')!r}, {str(BRIDGE)!r}],
                                input={check!r}, capture_output=True, text=True, timeout=30, check=True)
        assert "migrated: 1" in result.stdout, result
sys.setprofile(migrate)"""))
        self.synced()
        proc = subprocess.run([sys.executable, "-I", str(tracer), str(BRIDGE), "--serve", "--durable"],
                              input=f"1\tnull\t{self.log('a', 'KA')}\n", cwd=self.home, env=self.env,
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["result"]["status"], 0)
        self.assertNotEqual(old, self.inode(self.ledger))
        self.assertLessEqual({old, self.inode(self.ledger), self.inode(self.ledger.parent)}, self.synced())

    def test_retry_after_migration_then_rotation_syncs_replaced_segment(self):
        request = self.log("a", "KA")
        self.fail_sync(self.ledger)
        self.assertIn("error", self.serve(request)[0])
        self.fail_sync()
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
        calls = (self.home / "fsync.log").read_text().splitlines()
        self.assertEqual(calls.count("%s %s ok" % self.inode(self.ledger.parent)), 2)
        receipts = [json.loads(p.read_text()) for p in (self.home / ".idempotency").glob("*.json")]
        self.assertEqual([r["streams"] for r in receipts], [[str(self.ledger.resolve())]] * 2)

    def test_new_folders_sync_their_parents_up_to_an_existing_one(self):
        """A retry after the folders age past a new group's start syncs them without using timestamps."""
        (self.home / "cfg").mkdir()
        self.env["AGENT_ORCHESTRATION_ASSETS"] = str(self.home / "cfg/assets.yaml")
        (self.home / "cfg/assets.yaml").write_text("")
        ledger = self.home / "new/sub/ledger"
        self.assertEqual(self.serve(self.log("x", "KD", ledger))[0]["result"]["status"], 0)
        folders = [ledger.parent, ledger.parent.parent, self.home, self.home / "cfg/.idempotency", self.home / "cfg"]
        self.assertLessEqual({self.inode(folder) for folder in folders}, self.synced())
        time.sleep(1.1)
        self.assertEqual(self.serve(self.log("x", "KD", ledger))[0]["result"]["status"], 0)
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
        bad, good = self.serve(self.log("bad", "bad"), self.log("other", "other", self.home / "other"))
        self.assertEqual(bad["error"]["message"], SYNC_ERROR)
        self.assertEqual(good["result"]["status"], 0)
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
