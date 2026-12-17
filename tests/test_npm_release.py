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

from tests.fixtures.npm_bootstrap.publish_payloads import BYPASS_PAYLOADS, BYPASS_SECRETS, PUT_PATH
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
            XDG_STATE_HOME=str(home / "state"), GIT_CEILING_DIRECTORIES=str(home.resolve().parent),
            AO_NPM_RELEASE_LOCK=str(home / "release.lock"),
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
        self.now = 0
        self.enterContext(patch.object(bootstrap, "monotonic", side_effect=lambda: self.now))
        self.sleep = self.enterContext(patch.object(bootstrap, "sleep", side_effect=self.advance))
        self.enterContext(contextlib.chdir(home))

    def advance(self, seconds):
        self.now += seconds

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

    def test_release_authorization_forbidden_fails_without_readback(self):
        secret = (" Bearer npm_LiveSecretToken999 at"
                  " https://registry.example.com/auth/cli/xyz?token=abc otp=123456")
        rejected = "authorization or trusted publisher rejected"
        otp = "two-factor authentication (OTP) required"
        for reason, category in (
            ("You do not have permission to publish this package", rejected),
            ("You cannot publish over the previously published versions without 2FA", otp),
            ("You cannot publish over the previously published versions: 1.2.3 without 2FA", otp),
            ("You cannot publish over the previously published versions: 1.2.3 (without 2FA)", otp),
            ("You do not have permission to overwrite previously published versions", rejected),
            ("Forbidden:", rejected),
        ):
            message = reason + (secret if reason == "Forbidden:" else "")

            def deny(handler, message=message):
                handler.body()
                handler.respond({"error": message + "\nExtra registry details"}, 403)

            with self.subTest(reason=reason), patch.object(Handler, "do_PUT", deny), patch.object(
                    publish, "wait_for_registry", wraps=publish.wait_for_registry) as wait:
                out = self.invoke(failure="publish failed")
                self.assertIn("npm error code E403", out)
                self.assertIn(f"403 Forbidden - PUT {self.names[0]} - {category}", out)
                self.assertNotIn(reason, out)
                self.assertNotRegex(out, r"Extra registry details|npm_LiveSecretToken999|registry\.example\.com|123456")
                wait.assert_not_called()
        self.sleep.assert_not_called()

    def test_release_timeout_keeps_publish_error(self):
        errors = [
            (403, "Forbidden", "version already published",
             "You cannot publish over the previously published versions: 1.2.123456."),
            (409, "Conflict", "other npm error",
             "Conflict: Bearer npm_LiveSecretToken999 https://registry.example.com/auth/cli/xyz?token=abc"),
        ]
        for status, phrase, category, message in errors:
            def conflict(handler, status=status, message=message):
                handler.body()
                handler.respond({"error": message}, status)

            self.now = 0
            self.sleep.reset_mock()
            with self.subTest(status=status), patch.object(Handler, "do_PUT", conflict):
                out = self.invoke(failure="registry propagation timed out")
                self.assertIn(f"npm error code E{status} | {status} {phrase} - PUT {self.names[0]} - {category}", out)
                self.assertNotIn(message, out)
                self.assertNotRegex(out, r"Bearer|npm_(?:Secret|LiveSecret)|(?:auth|registry)\.example\.com")
                self.sleep.assert_called()

    def test_release_diagnostic_does_not_echo_registry_payloads(self):
        data = json.loads(self.manifest.read_text())
        for label, payload in {**BYPASS_PAYLOADS, "PUT path": "Forbidden: access denied"}.items():
            if label == "PUT path":
                self.registry.url += PUT_PATH
                self.manifest.write_text(json.dumps({**data, "registry": self.registry.url}))
                auth_scope = self.registry.url.removeprefix("http:")
                with (Path(os.environ["HOME"]) / ".npmrc").open("a") as npmrc:
                    npmrc.write(f"{auth_scope}:_authToken=fixture\n")
            requests = []

            def deny(handler, payload=payload, requests=requests):
                handler.body()
                requests.append(handler.path)
                handler.respond({"error": payload}, 403)

            with self.subTest(payload=label), patch.object(Handler, "do_PUT", deny):
                out = self.invoke(failure="publish failed")
                self.assertEqual([secret for secret in BYPASS_SECRETS if secret in out], [])
                self.assertIn(f"npm error code E403 | 403 Forbidden - PUT {self.names[0]} - ", out)
                self.assertTrue(requests)
                if label == "PUT path":
                    self.assertIn("RealPutPctTok999", requests[0])

    def test_release_timeout_excludes_resolved_publish_error(self):
        first, second = self.names[:2]
        original = Handler.do_PUT

        def put(handler):
            handler.server.conflict = handler.key == first
            handler.server.lag = 20 if handler.key == second else 0
            return original(handler)

        with patch.object(Handler, "do_PUT", put):
            out = self.invoke(failure=f"registry propagation timed out for {second}")
        self.assertEqual(self.registry.published, [first, second])
        self.assertNotIn("last publish error", out)
        self.assertNotIn("E409", out)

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
                self.registry.hidden[self.names[-1]] = 4
                self.sleep.reset_mock()
                self.assertNotIn("--renew-trust", self.invoke("reserved"))
                self.assertTrue(self.sleep.called)
                self.assertFalse(self.registry.published)

    def test_absent_reserved(self):
        def deny(handler):
            handler.body()
            handler.respond({"error": "denied"}, 403)

        with patch.object(Handler, "do_PUT", deny):
            self.invoke("reserved", "--renew-trust")
        self.assertEqual(self.now, 30)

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

    def test_release_conflict_forbidden_waits_for_readback(self):
        self.invoke()
        self.registry.published.clear()
        first = self.names[0]
        for name in self.names[1:]:
            del self.registry.packages[name]
        self.registry.hidden[first] = 4
        self.assertNotIn("--renew-trust", self.invoke())
        self.assertTrue(self.sleep.called)
        self.assertEqual(self.registry.published, self.names[1:])
        self.registry.hidden[first] = 4
        self.registry.packages[first]["versions"]["1.2.3"]["dist"]["integrity"] = "wrong"
        self.assertNotIn("--renew-trust", self.invoke(failure="integrity mismatch"))
