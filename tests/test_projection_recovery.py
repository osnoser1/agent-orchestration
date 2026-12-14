"""Recovery and contention at the private helper boundary."""

import base64
from concurrent.futures import ThreadPoolExecutor
import contextlib
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Barrier
import time
import unittest

from unittest.mock import patch

from tests._isolation import isolate_module
from tests._projection_process import Driver, ENGINE, NODE, ROOT, compile_helper, lease, pointer

setUpModule = isolate_module
NATIVE = os.environ.get("PROJECTION_NATIVE") == "1"
CRASH = """
import os, signal, sys, json
from tests._projection_process import Driver
path, phase, target, cmd = sys.argv[1:]
driver = Driver(path, json.loads(cmd), TEST_PHASE=phase)
driver.mode = b"S"
def stop(name, proc):
    if name != phase:
        return
    if target == "helper":
        proc.kill()
        proc.wait()
        sys.exit(72)
    if target == "group":
        os.killpg(os.getpgrp(), signal.SIGKILL)
    os.kill(os.getpid(), signal.SIGKILL)
driver.phase = stop
driver.run("one", True)
"""
CHECK = """
import { DatabaseSync } from "node:sqlite";
for (const file of process.argv.slice(1)) {
  const db=new DatabaseSync(file,{readOnly:true});
  const result=db.prepare("PRAGMA integrity_check").all()
  if(result.length!==1 || result[0].integrity_check!=="ok") throw new Error("integrity")
  db.close()
}
"""


@unittest.skipUnless(os.name == "posix" and (NODE.exists() or NATIVE), "requires the pinned runtime")
class TestRecovery(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if NATIVE:
            scratch = TemporaryDirectory()
            cls.addClassCleanup(scratch.cleanup)
            cls.cmd = [Path(scratch.name) / "entry"]
            cls.fixture = [Path(scratch.name) / "fixture"]
            compile_helper(cls.cmd[0])
            compile_helper(cls.fixture[0], "fixture")
        else:
            cls.cmd = [NODE, ENGINE / "src/index-store/entry.ts"]
            cls.fixture = [NODE, ENGINE / "src/index-store/fixture.ts"]

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, XDG_STATE_HOME=str(self.root / "state"), XDG_CACHE_HOME=str(self.root / "cache")))
        self.path = self.root / "ledger"
        self.driver = Driver(self.path, self.cmd)

    def hit(self, key="", write=False, query=None):
        result = self.driver.run(key, write, query)
        self.assertEqual(result["backend"], "sqlite", self.driver.warning)
        return result

    def current(self):
        return self.driver.cache / (pointer(self.driver.cache)["generation"]+".sqlite")

    def integrity(self):
        locks = list(self.root.glob("*.lock.sqlite"))
        self.assertEqual(len(locks), 3)
        subprocess.run([NODE, "-e", CHECK, self.current(), *locks], check=True)

    def test_handoff_layout_and_alias(self):
        alias = self.root / "alias"
        alias.symlink_to(self.path)
        old = Driver(alias, self.cmd)
        old.scan("old", True)
        self.assertTrue(self.hit("old", True)["found"])
        self.assertFalse(Path(str(self.path)+".order").exists())
        for mode in (b"S", b"M", b"S"):
            self.driver.mode = mode
            self.assertTrue(self.hit("old", True)["found"])
        self.assertFalse(self.hit("new", True)["found"])
        self.assertTrue(old.scan("new", True)["found"])
        self.assertEqual(len(list(old.store.iter_entries(strict=True))), 2)
        self.integrity()

    def test_positions_and_usage_after_replay(self):
        self.path.write_bytes(b'\r\ninvalid\r{"ref":"a","event":"select"}\n')
        self.hit()
        with self.path.open("ab") as stream:
            stream.write(b'{"event":"usage","run_key":"a","idempotency_key":"u"}\n')
            stream.write(b'{"ref":"a","data":"' + b"x"*20000 + b'"}\n')
        result = self.hit(query=dict(kind="ref", key="a"))
        self.assertEqual(result["scanned"], 2)
        actual = [(r["position"], json.loads(base64.b64decode(r["bytes"]))) for r in result["rows"]]
        self.assertEqual(actual, list(self.driver.store.query_ref("a")))
        usage = self.hit(query=dict(kind="usage", keys=["x", "a", "a"], identities=["u", "z"]))
        self.assertEqual((usage["total"], usage["recorded"], usage["identities"]), (1, ["a"], ["u"]))
        self.assertEqual(usage["bytes"], 0)

    def test_ordered_split_candidates_and_digest_collision(self):
        self.driver.mode = b"S"
        store = self.driver.store
        with store.both_locks():
            mode = store._switch_locked(b"S")
            store._write(store.path, [
                dict(event="select", ref="a", repo="r", trace_id="t"),
                dict(event="complete", ref="a", repo="s", role="reviewer"),
                dict(event="note", ref="b", repo="r", trace_id="t"),
                dict(event="complete", ref="a", repo="r"),
            ], mode, 0, False)
            store._write(store.usage, [dict(event="usage", run_key="first", idempotency_key="u")], mode, 0, False)
            store._write(store.usage, [dict(event="usage", run_key="last", idempotency_key="v")], mode, 1, False)
        decisions = list(store.iter_decisions())
        for query, matches in [
            (dict(kind="raw", ref="a"), lambda row: row["ref"] == "a"),
            (dict(kind="attempt", ref="a", role="implementer"),
             lambda row: row["ref"] == "a" and store.ledger._entry_role(row) == "implementer"
             and row["event"] in ("select", "complete")),
            (dict(kind="repo", ref="a", repo="r"), lambda row: (row["ref"], row["repo"]) == ("a", "r")),
            (dict(kind="trace", trace="t"), lambda row: row.get("trace_id") == "t"),
            (dict(kind="event", event="complete"), lambda row: row["event"] == "complete"),
        ]:
            with self.subTest(query=query):
                actual = []
                for candidate in self.hit(query=query)["rows"]:
                    row = json.loads(base64.b64decode(candidate["bytes"]))
                    self.assertGreater(row.pop("_ledger_order"), 0)
                    actual.append((candidate["position"], row))
                self.assertEqual(actual, [(pos, row) for pos, row in decisions if matches(row)])
        inject = """
        import { openProjection, digest } from "./engine/src/projection/sqlite.ts"
        const db = openProjection(process.argv[1])
        db.prepare("INSERT INTO usage_run_keys SELECT ?,segment,byte_start,byte_len FROM usage_run_keys").run(digest("absent"))
        db.close()
        """
        before = self.current()
        subprocess.run([NODE, "-e", inject, before], cwd=ROOT, check=True)
        keys = ["last", "absent", "first", "last"]
        result = self.hit(query=dict(kind="usage", keys=keys, identities=["v", "missing", "u"]))
        usage = [r["run_key"] for _, r in store.iter_entries(strict=True) if r["event"] == "usage"]
        self.assertEqual(self.current(), before)
        self.assertEqual(result["recorded"], [key for key in dict.fromkeys(keys) if key in usage])
        self.assertEqual(result["total"], len(usage))
        self.assertEqual(result["identities"], ["v", "u"])

    def test_unterminated_and_replacement(self):
        self.hit("old", True)
        self.path.write_text('{"idempotency_key":"new"}')
        result = self.driver.run("new", True)
        self.assertEqual((result["backend"], result["found"]), ("scanner", True))
        self.assertEqual((result["scanned"], result["bytes"]), (1, self.path.stat().st_size))
        self.assertEqual(self.path.read_text(), '{"idempotency_key":"new"}')
        self.path.write_text('{"idempotency_key":"new"}\n')
        self.assertFalse(self.hit("old")["found"])
        self.path.write_text('{"idempotency_key":"two"}\n')
        self.assertFalse(self.hit("new")["found"])
        self.assertTrue(self.hit("two")["found"])
        self.path.rename(self.root / "backup")
        self.path.write_bytes(b'{"idempotency_key":"six"}\n'+b" "*65536+b"\n")
        self.assertFalse(self.hit("two")["found"])
        self.assertTrue(self.hit("six")["found"])

    def test_retirement_boot_and_corruption(self):
        self.hit("a", True)
        old = self.current()
        with lease(self.driver.cache, old.stem):
            self.driver = Driver(self.path, self.fixture, TEST_BOOT="second")
            self.assertTrue(self.hit("a")["found"])
            self.assertNotEqual(self.current(), old)
            self.assertTrue(old.exists())
        for suffix in ("-wal", "-shm", "-journal"):
            Path(str(old)+suffix).write_bytes(b"stale")
        self.current().write_bytes(b"not a sqlite database"*100)
        self.assertTrue(self.hit("a")["found"])
        self.assertFalse(list(old.parent.glob(old.stem+"*")))
        self.integrity()
        driver = Driver(self.path, self.fixture, TEST_BOOT="")
        self.assertEqual(driver.run("a")["backend"], "scanner")
        self.assertEqual(driver.publications, 0)

    def test_permanent_lock_damage_and_real_busy(self):
        self.hit("one", True)
        original = self.current()
        lock = Path(str(self.path)+".lock.sqlite")
        code = """
        import {DatabaseSync} from "node:sqlite"
        const db=new DatabaseSync(process.argv[1])
        db.exec("PRAGMA synchronous=OFF; BEGIN IMMEDIATE")
        console.log("locked")
        process.stdin.once("data",()=>db.close())
        """
        with subprocess.Popen([NODE, "-e", code, lock], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
            try:
                self.assertEqual(proc.stdout.readline(), b"locked\n")
                self.driver.settings["timeout"] = 1000
                self.assertEqual(self.driver.run("one")["backend"], "scanner")
            finally:
                proc.communicate(b"x", timeout=10)
        self.assertEqual(self.driver.failures, 0)
        self.assertEqual(self.current(), original)
        lock.write_bytes(b"damaged"*200)
        self.assertEqual(self.driver.run("two", True)["backend"], "scanner")
        self.assertIn("permanent lock", self.driver.warning)
        self.assertEqual(lock.read_bytes(), b"damaged"*200)
        self.assertEqual(self.current(), original)

    def test_build_catches_up_without_blocking_canonical_writer(self):
        self.driver.scan("existing", True)
        builder = Driver(self.path, self.fixture, TEST_PHASE="staged")
        events = []

        def during_build(name, proc):
            if name == "staged":
                events.append(self.driver.run("concurrent", True)["backend"])

        builder.phase = during_build
        answer = builder.run("concurrent")
        self.assertEqual(events, ["scanner"])
        self.assertEqual((answer["backend"], answer["found"]), ("sqlite", True))
        self.assertEqual(builder.publications, 1)
        self.assertEqual(self.driver.publications, 0)

    def test_error_classes_and_build_cap(self):
        self.hit("seed", True)
        old = self.current()
        self.driver.scan("tail", True)
        for phase in ("setup", "commit", "integrity"):
            for code in (261, 262):
                with self.subTest(phase=phase, code=code):
                    driver = Driver(self.path, self.fixture, TEST_PHASE=phase, TEST_ERROR=str(code))
                    if phase == "integrity":
                        driver.env["TEST_BOOT"] = "next"
                    driver.settings["timeout"] = 1000
                    result = driver.run("tail")
                    self.assertEqual((result["backend"], result["found"]), ("scanner", True))
                    self.assertEqual((driver.failures, driver.publications, self.current()), (0, 0, old))
        for code in (13, 10, 8, 42):
            driver = Driver(self.path, self.fixture, TEST_PHASE="replay", TEST_ERROR=str(code))
            self.assertEqual(driver.run("tail")["backend"], "scanner")
            self.assertEqual((driver.failures, self.current()), (0, old))
        self.assertEqual(self.hit("tail")["scanned"], 1)
        driver = Driver(self.path, self.fixture, TEST_PHASE="setup", TEST_ERROR="267")
        self.assertEqual(driver.run("tail")["backend"], "scanner")
        self.assertEqual((driver.failures, driver.publications, self.current()), (2, 0, old))
        self.assertEqual(len(driver.friction), 1)
        self.assertIn("AO_LEDGER_INDEX=0", driver.warning)
        self.integrity()

    def test_mixed_readers_and_writers(self):
        self.hit("seed", True)
        count = 48 if NATIVE else 6
        barrier = Barrier(count)

        def enter(index):
            driver = Driver(self.path, self.cmd)
            barrier.wait(timeout=30)
            if index % 3 == 0:
                result = driver.run("seed")
                self.assertTrue(result["found"])
            else:
                key = "same" if index % 3 == 1 else str(index)
                result = driver.run(key, True)
            self.assertEqual(result["backend"], "sqlite", driver.warning)
            self.assertIsNone(driver.warning)

        with ThreadPoolExecutor(count) as pool:
            list(pool.map(enter, range(count)))
        keys = [row["idempotency_key"] for _, row in self.driver.store.iter_entries(strict=True)]
        self.assertCountEqual(keys, ["seed", "same", *map(str, range(2, count, 3))])
        self.integrity()

    def test_rotation_rollup_and_removal(self):
        self.hit("first", True)
        old = self.current()
        number = "0000000000000001"
        archive = self.root / ("ledger.archive-"+number)
        self.path.rename(archive)
        self.driver.scan("last", True)
        self.assertTrue(self.hit("first")["found"])
        self.assertEqual(self.current(), old)
        rollup = self.root / ("ledger.rollup-"+number)
        rollup.write_text('{"idempotency_key":"replacement"}\n')
        (self.root / "ledger.rollup").write_text(json.dumps(dict(version=1, through=number, sources={})))
        self.assertFalse(self.hit("first")["found"])
        self.assertTrue(self.hit("replacement")["found"])
        self.assertNotEqual(self.current(), old)
        rollup.write_bytes(b"")
        self.assertFalse(self.hit("replacement")["found"])
        self.assertTrue(self.hit("last")["found"])

    def test_disconnected_finish_does_not_reissue(self):
        self.hit()
        calls = []

        def disconnect(name, proc):
            if name == "appended":
                calls.append(name)
                proc.kill()
                proc.wait()

        self.driver.phase = disconnect
        self.assertFalse(self.hit("once", True)["found"])
        self.assertIsNotNone(self.driver.warning)
        self.assertTrue(self.hit("once", True)["found"])
        self.assertEqual(calls, ["appended"])
        self.assertEqual(len(list(self.driver.store.iter_entries(strict=True))), 1)

    def test_invalid_utf8_and_missing_helper(self):
        self.path.write_bytes(b"\xff\n")
        with self.assertRaises(UnicodeDecodeError):
            self.driver.run("one", True)
        self.assertEqual(self.path.read_bytes(), b"\xff\n")
        self.path.unlink()
        unavailable = Driver(self.path, [self.root / "missing"])
        self.assertEqual(unavailable.run("one", True)["backend"], "scanner")
        self.assertTrue(self.hit("one")["found"])

    def test_metadata_drift_and_pointer_loss(self):
        self.hit("a", True)
        for sql in ("DELETE FROM segments", "UPDATE meta SET boot_kind='old'", "UPDATE meta SET ledger='wrong'"):
            old = self.current()
            script = """
            import {DatabaseSync} from "node:sqlite"
            const db=new DatabaseSync(process.argv[1])
            db.exec("PRAGMA synchronous=OFF")
            db.exec(process.argv[2])
            db.close()
            """
            subprocess.run([NODE, "-e", script, old, sql], check=True)
            self.assertTrue(self.hit("a")["found"])
            self.assertNotEqual(self.current(), old)
        (self.driver.cache / "current").write_bytes(b"{")
        self.assertTrue(self.hit("a")["found"])
        self.current().unlink()
        self.assertTrue(self.hit("a")["found"])
        self.integrity()

    def test_large_source_and_order_reset(self):
        self.path.write_bytes((b" "*65535 + b"\n")*16 + b'{"ref":"tail"}\n')
        result = self.hit(query=dict(kind="ref", key="tail"))
        self.assertEqual(result["rows"][0]["start"], 1048576)
        self.driver.mode = b"S"
        self.hit("one", True)
        old = self.current()
        Path(self.driver.store.order).write_bytes(b"S")
        self.assertTrue(self.hit("one")["found"])
        self.assertNotEqual(self.current(), old)
        self.assertEqual(self.hit(query=dict(kind="ref", key="tail"))["rows"][0]["position"], 16)

    def test_ambiguous_source_and_cache_permissions(self):
        self.hit("one", True)
        alias = self.root / "hardlink"
        os.link(self.path, alias)
        self.assertEqual(self.driver.run("one")["backend"], "scanner")
        alias.unlink()
        self.driver.cache.chmod(0o755)
        self.assertEqual(self.driver.run("one")["backend"], "scanner")
        self.driver.cache.chmod(0o700)
        self.assertTrue(self.hit("one")["found"])

    def wait_for_orphan(self, pgid):
        deadline = time.monotonic() + 5
        while True:
            try:
                os.killpg(pgid, 0)
            except ProcessLookupError:
                return
            except PermissionError:
                # macOS reports EPERM while the last group member is an exiting zombie.
                pass
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(pgid, signal.SIGKILL)
                self.fail(f"Orphaned helper group {pgid} still alive five seconds after EOF")
            time.sleep(min(0.01, remaining))

    def test_interrupted_lock_initialization(self):
        script = """
        import { openProjection } from "./engine/src/projection/sqlite.ts"
        process.umask(0o077)
        const db = openProjection(process.argv[1])
        db.exec("BEGIN IMMEDIATE")
        process.kill(process.pid,"SIGKILL")
        """
        lock = Path(str(self.path)+".rebuild.lock.sqlite")
        crash = subprocess.run([NODE, "-e", script, lock], cwd=ROOT, timeout=10)
        self.assertEqual(crash.returncode, -signal.SIGKILL)
        inode = lock.stat().st_ino
        self.assertGreater(lock.stat().st_size, 0)
        self.hit("one", True)
        self.assertEqual(lock.stat().st_ino, inode)
        damage = """
        import { openProjection } from "./engine/src/projection/sqlite.ts"
        const db = openProjection(process.argv[1])
        if(db.prepare("PRAGMA user_version").get().user_version !== 1) throw new Error("missing version")
        db.exec("DROP TABLE guard")
        db.close()
        """
        subprocess.run([NODE, "-e", damage, lock], cwd=ROOT, check=True)
        self.current().unlink()
        self.assertEqual(self.driver.run("one")["backend"], "scanner")
        self.assertIn("permanent lock", self.driver.warning)

    def test_header_contention(self):
        script = """
        import { DatabaseSync } from "node:sqlite"
        import { Worker } from "node:worker_threads"
        const db = new DatabaseSync(process.argv[1])
        db.exec("BEGIN EXCLUSIVE")
        const child = new Worker(`import { openProjection } from "./engine/src/projection/sqlite.ts";
          import { parentPort, workerData } from "node:worker_threads";
          parentPort.postMessage("ready");
          const writer = openProjection(workerData);
          if (writer.prepare("PRAGMA busy_timeout").get().timeout !== 0) throw Error("writer timeout");
          writer.close()`, {eval: true, workerData: process.argv[1]})
        child.once("message", () => setTimeout(() => db.close(), 50))
        """
        subprocess.run([NODE, "-e", script, self.path], cwd=ROOT, check=True, timeout=10)

    def test_order_replaced_after_build(self):
        self.driver.mode = b"S"
        self.driver.scan("seed", True)
        builder = Driver(self.path, self.fixture, TEST_PHASE="closed")
        builder.mode = b"S"
        calls = []

        def reset(name, proc):
            if name == "closed":
                calls.append(name)
                if len(calls) == 1:
                    Path(builder.store.order).write_bytes(b"S")

        builder.phase = reset
        result = builder.run("seed")
        self.assertEqual((result["backend"], result["found"]), ("sqlite", True), builder.warning)
        self.assertEqual((len(calls), builder.failures), (2, 0))

    def test_validate_overflow_retries_outside_locks(self):
        builder = Driver(self.path, self.fixture, TEST_PHASE="staged")
        calls = []

        def grow(name, proc):
            if name != "staged":
                return
            calls.append(name)
            if len(calls) <= 2:
                self.driver.scan("x"*65536+str(len(calls)), True)

        builder.phase = grow
        result = builder.run("x"*65536+"2")
        self.assertEqual((result["backend"], result["found"]), ("sqlite", True), builder.warning)
        self.assertEqual((len(calls), builder.failures, builder.friction), (3, 0, []))

    def test_crash_matrix(self):
        phases = ("elected", "setup", "staged", "commit", "built", "checkpoint", "integrity", "closed",
                  "validate", "before", "after", "reserved", "appended", "replay", "committed", "finish")
        for phase in phases:
            for target in (("helper", "parent", "group") if NATIVE else ("helper",)):
                with self.subTest(phase=phase, target=target):
                    self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
                    self.path = self.root / "ledger"
                    self.driver = Driver(self.path, self.cmd)
                    self.driver.mode = b"S"
                    if phase in ("reserved", "appended", "replay", "committed", "finish"):
                        self.hit()
                    self.driver.scan("seed", True)
                    command = [sys.executable, "-c", CRASH, self.path, phase, target, json.dumps(list(map(str, self.fixture)))]
                    with subprocess.Popen(command, start_new_session=True, cwd=ROOT) as result:
                        try:
                            result.wait(timeout=20)
                        except subprocess.TimeoutExpired:
                            os.killpg(result.pid, signal.SIGKILL)
                            raise
                    if target in ("parent", "group"):
                        self.wait_for_orphan(result.pid)
                    self.assertEqual(result.returncode, 72 if target == "helper" else -signal.SIGKILL)
                    published = pointer(self.driver.cache) is not None
                    self.assertEqual(published, phase in ("after", "reserved", "appended", "replay", "committed", "finish"))
                    self.assertEqual(self.driver.store.has_idempotency_key("one"), phase in ("appended", "finish"))
                    self.hit("one", True)
                    self.assertTrue(self.driver.scan("one", True)["found"])
                    keys = [row["idempotency_key"] for _, row in self.driver.store.iter_entries(strict=True)]
                    self.assertEqual(keys, ["seed", "one"])
                    self.integrity()

    def test_single_flight(self):
        self.hit("seed", True)
        count = 128 if NATIVE else 6
        barrier = Barrier(count)
        def enter(i):
            driver = Driver(self.path, self.fixture, TEST_BOOT="changed")
            barrier.wait(timeout=30)
            driver.run(str(i % 32), True)
            return driver.publications
        with ThreadPoolExecutor(count) as pool:
            publications = sum(pool.map(enter, range(count)))
        self.assertEqual(publications, 1)
        self.assertEqual(len(list(self.driver.store.iter_entries(strict=True))), 1+min(count, 32))
        self.integrity()

    def darwin_syncs(self):
        libraries = []
        for name, flags in (("trace", []), ("witness", ["-DWITNESS"])):
            output = self.root / (name+".dylib")
            subprocess.run(["cc", "-dynamiclib", *flags, ROOT / "tests/_projection_sync.c", "-o", output], check=True)
            libraries.append(str(output))
        log = self.root / "calls"
        witness = self.root / "ledger.witness"
        self.driver.env.update(DYLD_INSERT_LIBRARIES=":".join(libraries),
                               SYNC_LOG=str(log), SYNC_WITNESS=str(witness))
        for i in range(3):
            self.assertFalse(self.hit("sync"+str(i), True)["found"])
            self.assertIsNone(self.driver.warning)
        self.assertTrue(log.is_file(), "DYLD interposition produced no native sync trace")
        observed = {}
        for line in log.read_text().splitlines():
            pid, operation, path = line.split(" ", 2)
            self.assertNotIn(".sqlite", Path(path).name, line)
            if Path(path) == witness:
                observed.setdefault(pid, set()).add(operation)
        self.assertEqual(len(observed), 3, "Each helper must record its own witness")
        for operations in observed.values():
            self.assertEqual(operations, {"fsync", "fdatasync", "fsync_nocancel", "fullsync", "fullsync_nocancel"})

    @unittest.skipUnless(sys.platform in ("linux", "darwin"), "requires POSIX tracing")
    def test_sole_connection_syncs(self):
        self.hit("seed", True)
        if sys.platform == "darwin":
            self.darwin_syncs()
            return
        if not shutil.which("strace"):
            if NATIVE:
                self.fail("Native recovery requires strace on Linux")
            self.skipTest("strace unavailable")
        counts = []
        for kind in ("scan", "run"):
            prefix = self.root / kind
            code = """
import sys,json,os
from tests._projection_process import Driver
with open(sys.argv[1]+".witness","wb") as witness:
    os.fsync(witness.fileno())
driver=Driver(sys.argv[1],json.loads(sys.argv[2]))
for i in range(3):
    op=sys.argv[3]
    result=getattr(driver,op)(op+str(i),True)
    if op=="run" and (result["backend"]!="sqlite" or driver.warning):
        raise AssertionError(driver.warning)
"""
            command = [sys.executable, "-c", code, self.path, json.dumps(list(map(str, self.cmd))), kind]
            subprocess.run(["strace", "-ff", "-yy", "-e", "trace=fsync,fdatasync", "-o", prefix, *command],
                           cwd=ROOT, check=True)
            calls = [line for p in self.root.glob(kind+".*") for line in p.read_text().splitlines()
                     if "sync(" in line and str(self.path) in line]
            self.assertFalse([line for line in calls if ".sqlite" in line])
            self.assertEqual(sum(".witness" in line for line in calls), 1)
            counts.append(len(calls)-1)
        self.assertEqual(counts[0], counts[1])
