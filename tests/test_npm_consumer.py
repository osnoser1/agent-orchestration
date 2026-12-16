import contextlib
import io
import json
import os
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
                       dict(tag_prefix="tools"), dict(entrypoint="../cli"), dict(enable_switch="bad="),
                       *(dict(wrapper={"bins": {alias: "bin/tools"}})
                         for alias in ("", ".x", "-x", "a/b", "a\\b"))]:
            data = json.loads(FIXTURE.read_text())
            data.update(fields)
            data["wrapper"]["name"] = "@example/tools"
            path.write_text(json.dumps(data))
            with self.subTest(fields=fields), patch.object(bootstrap, "read") as read, \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(bootstrap.main(["--manifest", str(path), "--apply"]), 1)
                self.assertEqual(publish.main(["check", "--manifest", str(path)]), 1)
                read.assert_not_called()

    def test_bootstrap(self):
        with patch.object(bootstrap, "npm_authenticated", return_value=True), \
                patch.object(bootstrap, "view", return_value=None), \
                patch.object(bootstrap, "environment") as environment, \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(bootstrap.main(["--manifest", str(FIXTURE)]), 0)
        plan = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(len(plan), 7)
        self.assertEqual(plan[0].get("bins"), {"tools": "bin/tools", "other": "bin/tools"})
        self.assertIs(plan[0]["includeDist"], True)
        self.assertEqual(environment.call_args.args[0]["tag_pattern"], "tools-v*")

    def test_reservations(self):
        actions = []

        def record(npm, command, cwd, retry):
            if command[3] == "publish":
                metadata = json.loads((Path(cwd) / "package.json").read_text())
                self.assertFalse({"bin", "bins", "includeDist"} & metadata.keys())
            if command[3] == "trust":
                self.assertIn("tools-release.yml", command)
                self.assertIn("example/tools", command)
            actions.append(command[3])

        with patch.dict(os.environ, AO_NPM_COMMAND=""), patch.object(bootstrap, "npm_authenticated", return_value=True), \
                patch.object(bootstrap, "view", return_value=None), patch.object(bootstrap, "environment", return_value=None), \
                patch.object(bootstrap, "publishers", return_value=("present", [])), \
                patch.object(bootstrap, "run_pty", side_effect=record), \
                patch.object(bootstrap.NpmCommand, "read", return_value=CompletedProcess([], 0, "latest: 0.0.0")), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(bootstrap.main(["--manifest", str(FIXTURE), "--apply"]), 0)
        self.assertEqual(actions, ["publish", "deprecate", "trust"] * 7)

    def test_overrides(self):
        args = ["--manifest-path", str(FIXTURE), "--tag-prefix", "alt-v*",
                "--enable-switch", "ALT_ENABLED", "--entrypoint", "dist/missing.js"]
        with patch.dict(os.environ, GITHUB_REF="refs/tags/alt-v1.0.0", TOOLS_PUBLISH="1", ALT_ENABLED="0"), \
                patch.object(publish.NpmCommand, "read") as read, contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(publish.main(["release", *args]), 0)
            self.assertEqual(publish.main(["release", *args[:-4]]), 1)
            self.assertIn("C2", out.getvalue())
            self.assertEqual(publish.main(["check", *args]), 1)
            read.assert_not_called()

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
