import contextlib
import io
import json
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tests.fixtures.npm_bootstrap.registry import Registry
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
        self.invoke("reserved", "integrity mismatch")
