import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import tarfile
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tests.fixtures.npm_bootstrap.registry import Handler, Registry
from tests.test_npm_consumer import FIXTURE
from tools import npm_bootstrap as bootstrap, npm_publish as publish


@unittest.skipUnless(os.getenv("AO_TEST_REAL_NPM") == "1", "requires loopback npm")
class ReleaseTests(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(TemporaryDirectory()))
        self.registry = registry = self.enterContext(Registry())
        self.enterContext(patch.dict(os.environ, dict(
            HOME=str(home), PATH=os.environ["PATH"], npm_config_fetch_retries="0",
            GITHUB_REF="refs/tags/tools-v1.2.3", GITHUB_REPOSITORY="example/tools",
            GITHUB_EVENT_NAME="release", TOOLS_PUBLISH="1"), clear=True))
        (home / ".npmrc").write_text(f"//127.0.0.1:{registry.server_port}/:_authToken=fixture\n")
        root = home / "npm"
        shutil.copytree(FIXTURE.parent, root)
        self.manifest = root / FIXTURE.name
        data = json.loads(self.manifest.read_text())
        data.update(registry=registry.url, propagation_timeout_seconds=30, platforms=data["platforms"][:2])
        self.manifest.write_text(json.dumps(data))
        self.names = [p["name"] for p in data["platforms"]] + [data["wrapper"]["name"]]
        (root / "assets").mkdir()
        for name in self.names[:-1]:
            short = name.split("/")[1]
            self.asset = root / "assets" / short
            shutil.copy2(root / "platforms" / short / "bin/tools", self.asset)
            self.asset.chmod(0o755)
        original = bootstrap.NpmCommand.command

        def command(npm, *args):
            self.assertEqual(npm.registry, registry.url)
            argv = original(npm, *args)
            if args[0] == "publish":
                argv[argv.index("--provenance")] = "--no-provenance"
            return argv

        self.enterContext(patch.object(bootstrap.NpmCommand, "command", command))
        self.sleep = self.enterContext(patch.object(bootstrap, "sleep"))
        lock = self.enterContext(patch.object(publish, "load_orch"))
        lock.return_value._file_lock.side_effect = lambda *a, **kw: contextlib.nullcontext(True)

    def invoke(self, mode="release", failure=None):
        if mode == "reserved":
            os.environ.update(GITHUB_REF="refs/heads/main", GITHUB_EVENT_NAME="workflow_dispatch")
        with contextlib.redirect_stdout(io.StringIO()) as output:
            code = publish.main([mode, "--manifest", str(self.manifest)])
        self.assertEqual(code, int(bool(failure)), output.getvalue())
        if failure:
            self.assertIn(failure, output.getvalue())
            self.assertIn("action: ", output.getvalue())
        return output.getvalue()

    def test_fresh_and_resume(self):
        self.registry.lag = 2
        self.invoke()
        self.assertEqual(self.registry.published, self.names)
        self.assertGreaterEqual(self.sleep.call_count, 2)
        self.assertFalse(self.registry.early_wrapper)
        for name in self.names[1:]:
            del self.registry.packages[name]
        self.registry.published.clear()
        self.invoke()
        self.assertEqual(self.registry.published, self.names[1:])
        del self.registry.packages[self.names[0]]
        self.registry.packages[self.names[1]]["versions"]["1.2.3"]["dist"]["integrity"] = "wrong"
        self.invoke(failure="integrity mismatch")
        self.assertEqual(self.registry.published, self.names[1:])

    def test_parity(self):
        self.asset.chmod(0o744)
        self.invoke(failure="mode mismatch")
        self.asset.chmod(0o755)
        self.asset.write_bytes(b"x" * self.asset.stat().st_size)
        self.invoke(failure="bytes mismatch")
        self.assertFalse(self.registry.published)

    def test_conflict(self):
        self.registry.conflict = True
        self.invoke()
        self.assertEqual(self.registry.published, self.names)

    def test_bad_conflict(self):
        self.registry.conflict = "corrupt"
        self.invoke(failure="integrity mismatch")
        self.assertEqual(self.registry.published, self.names[:1])

    def test_reserved(self):
        self.registry.lag = 2
        self.invoke("reserved")
        self.assertTrue(self.sleep.called)
        self.registry.packages.clear()
        self.registry.conflict = True
        self.invoke("reserved")
        self.registry.packages.clear()
        self.registry.conflict = "corrupt"
        self.registry.published.clear()
        out = self.invoke("reserved", "integrity mismatch")
        self.assertNotIn("rerun", out)
        self.assertEqual(self.registry.published, self.names[-1:])

    def test_a_latest_regression(self):
        os.environ["GITHUB_REF"] = "refs/tags/tools-v1.2.4"
        self.invoke()
        self.registry.published.clear()
        os.environ.update(GITHUB_REF="refs/tags/tools-v1.2.3", GITHUB_RUN_ID="77")
        out = self.invoke(failure="latest")
        self.assertNotIn("rerun", out)
        self.assertFalse(self.registry.published)
        for name in self.names:
            self.assertEqual(self.registry.packages[name]["dist-tags"]["latest"], "1.2.4")
        for name in (self.names[0], self.names[-1]):
            del self.registry.packages[name]
        os.environ["GITHUB_REF"] = "refs/tags/tools-v1.2.2"
        self.invoke(failure="latest")
        self.assertFalse(self.registry.published)

    def test_wrong_latest_after_conflict(self):
        self.registry.conflict = True
        original = Handler.do_PUT

        def put(handler):
            original(handler)
            handler.server.packages[handler.key]["dist-tags"]["latest"] = "9.9.9"

        with patch.object(Handler, "do_PUT", put):
            self.invoke(failure="check latest")
        self.assertEqual(self.registry.published, self.names[:1])

    def test_transient_poll_error(self):
        original = Handler.do_GET

        def get(handler):
            if handler.key in handler.server.published:
                return handler.respond({"error": "unavailable"}, 503)
            return original(handler)

        with patch.object(Handler, "do_GET", get):
            out = self.invoke(failure="could not read")
        self.assertIn("release workflow context", out)
        self.assertEqual(self.registry.published, self.names[:1])

    def test_asset_boundaries(self):
        os.environ["GITHUB_RUN_ID"] = "77"
        other = self.asset.rename(self.asset.with_suffix(".copy"))
        self.assertNotIn("rerun", self.invoke(failure="missing release asset"))
        self.asset.symlink_to(other)
        self.invoke(failure="missing release asset")
        self.asset.unlink()
        other.rename(self.asset)
        with self.asset.open("ab") as stream:
            stream.write(b"x")
        self.invoke(failure="bytes mismatch")
        self.assertFalse(self.registry.published)

    def test_nonexecutable_archive(self):
        original = publish.pack

        def pack(*args, **kwargs):
            batch = original(*args, **kwargs)
            with tarfile.open(batch[self.names[1]][0], "w:gz") as archive:
                archive.add(self.asset, "package/bin/tools")
            return batch

        self.asset.chmod(0o644)
        with patch.object(publish, "pack", pack):
            self.invoke(failure="mode mismatch")
        self.assertFalse(self.registry.published)

    def test_wrong_event(self):
        os.environ["GITHUB_EVENT_NAME"] = "pull_request"
        self.invoke(failure="unexpected release context")
        self.assertFalse(self.registry.published)

    def test_inflight_reserved(self):
        self.invoke("reserved")
        self.registry.published.clear()
        for status in (409, 403):
            with self.subTest(status=status):
                self.registry.duplicate_status = status
                self.registry.hidden[self.names[-1]] = 8
                self.sleep.reset_mock()
                self.assertNotIn("--renew-trust", self.invoke("reserved"))
                self.assertTrue(self.sleep.called)
                self.assertFalse(self.registry.published)

    def test_absent_reserved(self):
        def deny(handler):
            handler.body()
            handler.respond({"error": "denied"}, 403)

        with patch.object(Handler, "do_PUT", deny), patch.object(
                bootstrap, "monotonic", side_effect=[0, 0, 0, 0, 30, 30]):
            self.invoke("reserved", "--renew-trust")
        self.sleep.assert_called_once_with(12)

    def seed_reservations(self):
        with patch.dict(os.environ):
            self.invoke("reserved")
        self.registry.published.clear()

    def test_release_without_latest(self):
        self.seed_reservations()
        for package in self.registry.packages.values():
            self.assertNotIn("latest", package["dist-tags"])
        self.invoke()
        self.assertEqual(self.registry.published, self.names)

    def test_dangling_latest(self):
        self.seed_reservations()
        for name in (self.names[0], self.names[-1]):
            del self.registry.packages[name]
        self.registry.packages[self.names[1]]["dist-tags"]["latest"] = "2.0.0"
        self.invoke(failure="would move latest back from 2.0.0")
        self.assertFalse(self.registry.published)

    def test_inflight_platform_forbidden(self):
        self.invoke()
        self.registry.published.clear()
        first = self.names[0]
        for name in self.names[1:]:
            del self.registry.packages[name]
        self.registry.hidden[first] = 8
        self.assertNotIn("--renew-trust", self.invoke())
        self.assertTrue(self.sleep.called)
        self.assertEqual(self.registry.published, self.names[1:])
        self.registry.hidden[first] = 8
        self.registry.packages[first]["versions"]["1.2.3"]["dist"]["integrity"] = "wrong"
        self.assertNotIn("--renew-trust", self.invoke(failure="integrity mismatch"))
