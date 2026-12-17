import contextlib
import io
import json
import os
import shutil
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tools import npm_bootstrap as bootstrap, npm_publish as publish
from tests import test_npm_bootstrap, test_npm_publish

FIXTURE = Path(__file__).parent / "fixtures/npm_consumer/packages.json"
GOLDEN = FIXTURE.parent.parent / "npm-main-5edffdf3.txt"


def default_output():
    case = test_npm_bootstrap.BootstrapTests()
    with contextlib.ExitStack() as stack:
        stack.callback(case.doCleanups)
        case.setUp()
        result = case.bootstrap()
        case.assert_ok(result)
    case = test_npm_publish.PublishTests()
    with contextlib.ExitStack() as stack, contextlib.redirect_stdout(io.StringIO()) as output:
        stack.callback(case.doCleanups)
        case.setUp()
        for mode in ("check", "reserved"):
            case.assertEqual(publish.main([mode]), 0)
        print(publish.release_plan_line(lambda *_: (0, "1\n"), ".", "example/tools"))
    return (result.stdout + output.getvalue()).encode()


class ConsumerTests(unittest.TestCase):
    def test_defaults(self):
        self.assertEqual(default_output(), GOLDEN.read_bytes())

    def test_invalid_before_io(self):
        path = Path(self.enterContext(TemporaryDirectory())) / "packages.json"
        for fields in [dict(wrapper={"bin": "wrong", "bins": {"tools": "bin/tools"}}),
                       dict(wrapper={"bins": {}}), dict(wrapper={"bins": {"tools": "../x"}}),
                       dict(wrapper={"bin": "tools", "includeDist": 1}),
                       dict(propagation_timeout_seconds=0), dict(propagation_timeout_seconds=True),
                       dict(tag_prefix="*"), dict(tag_prefix="v*x*"), dict(entrypoint="dist/../x"),
                       dict(wrapper={"bins": {"a": "bin/a", "b": "bin/b"}}),
                       dict(trusted_publisher={**json.loads(FIXTURE.read_text())["trusted_publisher"],
                                               "tag_pattern": "v*"}),
                       dict(tag_prefix="tools"), dict(entrypoint="../cli"), dict(enable_switch="bad="),
                       *(dict(wrapper={"bins": {alias: "bin/tools"}})
                         for alias in ("", ".x", "-x", "a/b", "a\\b"))]:
            data = json.loads(FIXTURE.read_text())
            data.update(fields)
            data["wrapper"]["name"] = "@example/tools"
            path.write_text(json.dumps(data))
            with self.subTest(fields=fields), patch.object(bootstrap, "read") as read, \
                    contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(ValueError):
                    bootstrap.load_npm_manifest(path)
                self.assertEqual(bootstrap.main(["--manifest", str(path), "--apply"]), 1)
                self.assertEqual(publish.main(["check", "--manifest", str(path)]), 1)
                read.assert_not_called()

    def test_bootstrap(self):
        with patch.object(bootstrap, "npm_authenticated", return_value=True), \
                patch.object(bootstrap, "view", return_value=None), \
                patch.object(bootstrap, "environment") as environment, \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(bootstrap.main(["--manifest", str(FIXTURE)]), 0)
        self.assertIn("tag pattern: tools-v*", output.getvalue())
        plan = [json.loads(line) for line in output.getvalue().splitlines() if line.startswith("{")]
        self.assertEqual(len(plan), 7)
        self.assertEqual(plan[0].get("bins"), {"tools": "bin/tools", "other": "bin/tools"})
        self.assertIs(plan[0]["includeDist"], True)
        self.assertEqual(environment.call_args.args[0]["tag_pattern"], "tools-v*")
        self.assertEqual(environment.call_args.args[0]["propagation_timeout_seconds"], 600)

    def test_reservations(self):
        actions = []

        def view(npm, spec, *fields, **kwargs):
            if fields == ("version",):
                return bootstrap.PLACEHOLDER
            if fields == ("deprecated",):
                return bootstrap.DEPRECATION

        def record(npm, command, retry):
            if command[3] == "publish":
                metadata = json.loads((Path(command[4]) / "package.json").read_text())
                self.assertFalse({"bin", "bins", "includeDist"} & metadata.keys())
            if command[3] == "trust":
                self.assertIn("tools-release.yml", command)
                self.assertIn("example/tools", command)
            actions.append(command[3])

        with patch.dict(os.environ, AO_NPM_COMMAND=""), patch.object(bootstrap, "npm_authenticated", return_value=True), \
                patch.object(bootstrap, "view", side_effect=view), \
                patch.object(bootstrap, "environment", return_value=None), \
                patch.object(bootstrap, "publishers", return_value=("present", [])), \
                patch.object(bootstrap, "run_pty", side_effect=record), \
                patch.object(bootstrap.NpmCommand, "read", return_value=CompletedProcess([], 0, "latest: 0.0.0")), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(bootstrap.main(["--manifest", str(FIXTURE), "--apply"]), 0)
        self.assertEqual(actions, ["publish"] * 7 + ["deprecate"] * 7 + ["trust"] * 7)

    def test_manifest_propagation_timeout(self):
        manifest = Path(self.enterContext(TemporaryDirectory())) / "packages.json"
        manifest.write_text(json.dumps({**json.loads(FIXTURE.read_text()), "propagation_timeout_seconds": 24}))
        with patch.object(bootstrap, "npm_authenticated", return_value=True), \
                patch.object(bootstrap, "view", return_value=None), \
                patch.object(bootstrap, "environment", return_value=None), \
                patch.object(bootstrap, "run_pty") as write, \
                patch.object(bootstrap, "monotonic", side_effect=[0, 0, 24]), \
                patch.object(bootstrap, "sleep") as sleep, contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(bootstrap.main(["--apply", "--manifest", str(manifest)]), 1)
        self.assertIn("propagation timed out", out.getvalue())
        self.assertIn(f"--apply --manifest {manifest}", out.getvalue())
        self.assertEqual(write.call_count, 7)
        sleep.assert_not_called()

    def test_resume_live_batch(self):
        names = list(test_npm_bootstrap.NAMES)
        actions = []

        def view(npm, spec, *fields, **kwargs):
            if fields == ("version", "--tag=latest"):
                return "0.0.0" if spec in names[:3] else None
            actions.append(("view", spec))
            return "0.0.0" if fields == ("version",) else bootstrap.DEPRECATION

        def publishers(npm, name, target, retry):
            actions.append(("list", name))
            return ("present", ["id"]) if name in names[:2] or ("trust", name) in actions else ("absent", [])

        def write(npm, argv, retry):
            if argv[3] == "publish":
                name = json.loads((Path(argv[4]) / "package.json").read_text())["name"]
            else:
                name = argv[5] if argv[3] == "trust" else argv[4].rsplit("@", 1)[0]
            actions.append((argv[3], name))

        def tags(command):
            actions.append(("tags", command[5]))
            return CompletedProcess(command, 0, "latest: 0.0.0")

        with patch.dict(os.environ, AO_NPM_COMMAND="", AO_NPM_PACKAGES_MANIFEST=str(bootstrap.DEFAULT_MANIFEST)), \
                patch.object(bootstrap, "npm_authenticated", return_value=True), \
                patch.object(bootstrap, "view", side_effect=view), \
                patch.object(bootstrap, "reservation_state", side_effect=lambda n, k, age: (k == names[2], False, False)), \
                patch.object(bootstrap, "publishers", side_effect=publishers), \
                patch.object(bootstrap, "run_pty", side_effect=write), \
                patch.object(bootstrap.NpmCommand, "read", side_effect=tags), \
                patch.object(bootstrap, "environment", return_value=None), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(bootstrap.main(["--apply"]), 0)
        self.assertIn("14 writes + 8 trust reads", out.getvalue())
        self.assertEqual(actions[:7], [("list", n) for n in names[:3]] + [("publish", n) for n in names[3:]])
        self.assertEqual(actions[7:11], [("view", n + "@0.0.0") for n in names[3:]])
        self.assertEqual(actions[11:21], [(op, n) for op in ("deprecate", "trust") for n in names[2:]])
        self.assertEqual(actions[-5:], [("list", n) for n in names[2:]])
        self.assertEqual(len(actions), 35)

    def test_overrides(self):
        args = ["--manifest-path", str(FIXTURE), "--tag-prefix", "alt-v*",
                "--enable-switch", "ALT_ENABLED", "--entrypoint", "dist/missing.js"]
        with patch.dict(os.environ, GITHUB_REF="refs/tags/alt-v1.0.0", GITHUB_REPOSITORY="other/repo", TOOLS_PUBLISH="1", ALT_ENABLED="0"), \
                patch.object(publish.NpmCommand, "read") as read, contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(publish.main(["release", *args]), 0)
            self.assertEqual(publish.main(["release", *args[:-4]]), 1)
            self.assertIn("unexpected release context", out.getvalue())
            self.assertEqual(publish.main(["check", *args]), 1)
            read.assert_not_called()

    def test_reserved_ignores_payload(self):
        staged = []

        def npm(command):
            source = Path(command[2])
            staged.append((sorted(str(p.relative_to(source)) for p in source.rglob("*") if p.is_file()),
                           json.loads((source / "package.json").read_text())))
            record = dict(filename=f"{len(staged)}.tgz", integrity="hash", files=[])
            (Path(command[command.index("--pack-destination") + 1]) / record["filename"]).touch()
            return CompletedProcess(command, 0, json.dumps([record]))

        lock_dir = self.enterContext(TemporaryDirectory())
        env = dict(GITHUB_REF="refs/heads/main", GITHUB_EVENT_NAME="workflow_dispatch",
                   AO_NPM_RELEASE_LOCK=str(Path(lock_dir) / "release.lock"),
                   GITHUB_REPOSITORY="example/tools", GITHUB_RUN_ID="1")
        with patch.dict(os.environ, env), patch.object(publish.NpmCommand, "read", side_effect=npm), \
                patch.object(publish, "publish_batch") as reserve, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(publish.main(["reserved", "--manifest", str(FIXTURE)]), 0)
        reserve.assert_called_once()
        self.assertEqual(len(staged), 7)
        for files, metadata in staged:
            self.assertEqual(files, ["README.md", "package.json"])
            self.assertFalse({"bin", "main", "optionalDependencies"} & metadata.keys())

    def test_unset_switch(self):
        with patch.dict(os.environ, {}, clear=True), contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(publish.main(["release", "--manifest", str(FIXTURE)]), 0)
            self.assertIn("npm: disabled", output.getvalue())

    def test_prerelease(self):
        with patch.dict(os.environ, GITHUB_REF="refs/tags/tools-v1.2.3-rc.1"), \
                patch.object(publish, "pack") as pack, contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(publish.main(["release", "--dry-run", "--manifest", str(FIXTURE)]), 1)
            self.assertIn("unexpected release version", output.getvalue())
            pack.assert_not_called()

    def test_extra_file(self):
        record = dict(filename="x.tgz", integrity="hash", files=[dict(path=f) for f in
                      ["bin/tools", "dist/cli.js", "package.json", "extra"]])
        with patch.object(publish.NpmCommand, "read", return_value=CompletedProcess([], 0, json.dumps([record]))) as npm, \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(publish.main(["check", "--manifest", str(FIXTURE)]), 1)
            self.assertEqual(npm.call_count, 1)

    def invalid_tree(self, change):
        root = Path(self.enterContext(TemporaryDirectory())) / "fixture"
        shutil.copytree(FIXTURE.parent, root)
        change(root)
        with patch.object(publish.NpmCommand, "read") as npm, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(publish.main(["check", "--manifest", str(root / FIXTURE.name)]), 1)
            npm.assert_not_called()

    def test_dist_symlink(self):
        self.invalid_tree(lambda root: (root / "dist/link").symlink_to("cli.js"))

    def test_non_executable(self):
        self.invalid_tree(lambda root: (root / "bin/tools").chmod(0o644))

    def test_consumer(self):
        packed, published = [], []

        def npm(command):
            if command[1] == "publish":
                self.assertIn("--dry-run", command)
                published.append(command[2])
                return CompletedProcess(command, 0)
            source = Path(command[2])
            metadata = json.loads((source / "package.json").read_text())
            files = sorted(str(f.relative_to(source)) for f in source.rglob("*") if f.is_file())
            if not packed:
                self.assertEqual(files, ["bin/tools", "dist/cli.js", "package.json"])
                self.assertEqual(metadata["bin"], {"tools": "bin/tools", "other": "bin/tools"})
                self.assertEqual(metadata["type"], "module")
                self.assertEqual(metadata["main"], "dist/cli.js")
                self.assertEqual(len(metadata["optionalDependencies"]), 6)
            else:
                self.assertEqual(files, ["bin/tools", "package.json"])
                self.assertNotIn("bin", metadata)
                self.assertIn("cpu", metadata)
            packed.append(metadata["version"])
            record = dict(filename=f"{len(packed)}.tgz", integrity="hash", files=[dict(path=f) for f in files])
            return CompletedProcess(command, 0, json.dumps([record]))

        args = ["--manifest", str(FIXTURE)]
        with patch.object(publish.NpmCommand, "read", side_effect=npm), \
                patch.dict(os.environ, GITHUB_REF="refs/tags/v0.1.0", TOOLS_PUBLISH="1"), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(publish.main(["release", "--dry-run", *args]), 1)
            self.assertIn("unexpected release tag", output.getvalue())
            self.assertFalse(packed)
            os.environ["GITHUB_REF"] = "refs/tags/tools-v0.1.0"
            self.assertEqual(publish.main(["release", "--dry-run", *args]), 0)
            self.assertEqual(packed, ["0.1.0"] * 7)
            self.assertEqual(len(published), 7)
            packed.clear()
            self.assertEqual(publish.main(["check", *args]), 0)
            self.assertEqual(len(packed), 7)
            self.assertEqual(len(published), 7)


@unittest.skipUnless(os.getenv("AO_TEST_REAL_NPM") == "1", "set AO_TEST_REAL_NPM=1 for the loopback registry")
class RealNpmTests(unittest.TestCase):
    def test_nested_workspace(self):
        from tests.fixtures.npm_bootstrap.registry import Registry

        home = Path(self.enterContext(TemporaryDirectory()))
        registry = self.enterContext(Registry())
        workspace = home / "workspace"
        checkout = workspace / "vendor/checkout"
        checkout.mkdir(parents=True)
        (workspace / "package.json").write_text(json.dumps({
            "name": "workspace", "private": True, "workspaces": ["vendor/*"],
            "devEngines": {"packageManager": {"name": "npm", "version": "0.0.0", "onFail": "error"}},
        }))
        (checkout / "package.json").write_text('{"name":"checkout","version":"1.0.0"}')
        for project in (workspace, checkout):
            (project / ".npmrc").write_text("offline=true\n")
        (home / ".npmrc").write_text(f"//127.0.0.1:{registry.server_port}/:_authToken=fixture\n")
        data = json.loads(bootstrap.DEFAULT_MANIFEST.read_text())
        (checkout / "packages.json").write_text(json.dumps({**data, "registry": registry.url, "platforms": []}))
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(home), "PATH": os.environ["PATH"], "AO_NPM_COMMAND": "npm", "npm_config_fetch_retries": "0",
        }, clear=True))
        self.enterContext(contextlib.chdir(checkout))
        self.enterContext(patch("tempfile.tempdir", str(checkout)))
        self.enterContext(patch.object(bootstrap, "environment", return_value=None))
        original = bootstrap.NpmCommand.command

        def command(npm, *args):
            self.assertEqual(npm.registry, registry.url)
            return original(npm, *args)

        self.enterContext(patch.object(bootstrap.NpmCommand, "command", command))
        self.enterContext(patch.object(bootstrap, "monotonic", return_value=0))
        self.enterContext(patch.object(bootstrap, "sleep", side_effect=AssertionError("unexpected registry delay")))
        args = ["--manifest", "packages.json"]
        for main, mode in ((publish.main, ["verify"]), (bootstrap.main, ["--apply", "--skip-trust"])):
            with self.subTest(mode=mode), contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(main([*mode, *args]), 0, output.getvalue())
        self.assertEqual(registry.writes, ["publish", "deprecate"])

    def test_loopback(self):
        from tests.fixtures.npm_bootstrap.registry import Registry
        cli = shutil.which("npm")
        self.assertIsNotNone(cli, "install npm before running loopback tests")
        home = Path(self.enterContext(TemporaryDirectory()))
        env = {"HOME": str(home), "PATH": os.environ["PATH"], "npm_config_fetch_retries": "0",
               "npm_config_cache": str(home / "cache"), "npm_config_update_notifier": "false"}
        self.enterContext(patch.dict(os.environ, env, clear=True))
        registry = self.enterContext(Registry())
        (home / ".npmrc").write_text(f"//127.0.0.1:{registry.server_port}/:_authToken=fixture\nloglevel=verbose\n")
        original = bootstrap.NpmCommand.command

        def command(npm, *args):
            self.assertEqual(npm.registry, registry.url)
            argv = original(npm, *args)[len(npm.prefix):]
            if args[0] == "publish" and "reserved" in args:
                self.assertIn("--provenance", argv)
                argv[argv.index("--provenance")] = "--no-provenance"
            return [str(cli), *argv]

        self.enterContext(patch.object(bootstrap.NpmCommand, "command", command))
        self.enterContext(patch.object(bootstrap, "environment", return_value=None))
        lock = self.enterContext(patch.object(publish, "load_orch"))
        lock.return_value._file_lock.side_effect = lambda *a, **kw: contextlib.nullcontext(True)
        for index, source in enumerate((bootstrap.DEFAULT_MANIFEST, FIXTURE)):
            with self.subTest(source=source):
                manifest = home / "packages.json"
                data = json.loads(source.read_text())
                manifest.write_text(json.dumps({**data, "registry": registry.url}))
                args = ["--manifest", str(manifest)]
                os.environ.update(GITHUB_REF="refs/heads/main", GITHUB_EVENT_NAME="workflow_dispatch",
                                  GITHUB_REPOSITORY=data["trusted_publisher"]["repository"])
                registry.writes.clear()
                registry.fail_deprecate = bool(index)
                registry.challenge = not index
                if index:
                    self.assertEqual(bootstrap.main(["--apply", *args]), 1)
                    self.assertEqual(registry.writes, ["publish"] * 7)
                with contextlib.redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(bootstrap.main(["--apply", *args]), 0, output.getvalue())
                if not index:
                    self.assertIn("need: npm-2fa " + registry.url + "auth", output.getvalue())
                self.assertEqual(registry.writes, ["publish"] * 7 + ["deprecate"] * 7 + ["trust"] * 7)
                if not index:
                    self.resume_live_batch(registry, args)
                registry.writes.clear()
                self.assertEqual(publish.main(["verify", *args]), 0)
                self.assertEqual(publish.main(["reserved", *args]), 0)
                self.assertEqual(publish.main(["verify", *args]), 0)
                if index:
                    doc = registry.packages[data["wrapper"]["name"]]
                    marker = doc["versions"].pop(bootstrap.OIDC_MARKER)
                    doc["versions"]["1.2.3"] = {**marker, "version": "1.2.3"}
                    doc["versions"]["1.2.4"] = {**marker, "version": "1.2.4", "dist": {}}
                    doc["dist-tags"] = {"latest": "1.2.4"}
                    doc["time"][bootstrap.PLACEHOLDER] = "2020-01-01T00:00:00Z"
                self.assertEqual(bootstrap.main(["--apply", "--renew-trust", *args]), 0)
                self.assertEqual(registry.writes, ["publish"] * 7)

    def resume_live_batch(self, registry, args):
        names = list(test_npm_bootstrap.NAMES)
        for name in names[3:]:
            del registry.packages[name]
        del registry.packages[names[2]]["versions"]["0.0.0"]["deprecated"]
        for name in names[2:]:
            del registry.trust[f"-/package/{name}/trust"]
        for entries in registry.trust.values():
            self.assertEqual(entries[0]["permissions"], ["createPackage"])
            entries[0]["permissions"].append("createStagedPackage")
        registry.writes.clear()
        self.assertEqual(bootstrap.main(["--apply", *args]), 0)
        self.assertEqual(registry.writes, ["publish"] * 4 + ["deprecate"] * 5 + ["trust"] * 5)
