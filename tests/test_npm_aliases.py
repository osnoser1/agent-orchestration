"""Per-alias launchers, wrapper exports and extra files, and the license fields of the npm consumer manifest."""

import contextlib
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import shutil
from subprocess import CompletedProcess, run
import tarfile
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch
from urllib.parse import unquote

from tools import npm_bootstrap as bootstrap, npm_publish as publish

FIXTURE = Path(__file__).parent / "fixtures/npm_aliases/packages.json"
ALIASES = ("alpha", "beta", "gamma")
PLATFORM = "@example/aliases-linux-x64-gnu"


DROP = object()


def copy_fixture(case, **changes):
    """A writable copy of the fixture; `wrapper` changes merge into the wrapper, others replace top-level keys."""
    root = Path(case.enterContext(TemporaryDirectory())) / "aliases"
    shutil.copytree(FIXTURE.parent, root)
    data = json.loads(FIXTURE.read_text())
    wrapper = changes.pop("wrapper", {})
    data["wrapper"].update(wrapper)
    for key in [key for key, value in wrapper.items() if value is DROP]:
        del data["wrapper"][key]
    for key, value in changes.items():
        if value is DROP:
            data.pop(key, None)
        else:
            data[key] = value
    (root / "packages.json").write_text(json.dumps(data))
    return root


def staged_packs(case, manifest, mode="check"):
    """Run the publisher against a fake npm and return {package name: (files, metadata)} for what it staged."""
    staged = {}

    def npm(command):
        source = Path(command[2])
        metadata = json.loads((source / "package.json").read_text())
        files = {str(f.relative_to(source)): (f.stat().st_mode & 0o7777, f.read_bytes())
                 for f in sorted(source.rglob("*")) if f.is_file()}
        staged[metadata["name"]] = (files, metadata)
        record = dict(filename=f"{len(staged)}.tgz", integrity="hash", files=[dict(path=f) for f in files])
        return CompletedProcess(command, 0, json.dumps([record]))

    with patch.object(publish.NpmCommand, "read", side_effect=npm), contextlib.redirect_stdout(io.StringIO()):
        case.assertEqual(publish.main([mode, "--manifest", str(manifest)]), 0)
    return staged


class SchemaTests(unittest.TestCase):
    def assert_invalid(self, root, **why):
        manifest = root / "packages.json"
        with patch.object(publish.NpmCommand, "read") as npm, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(publish.main(["check", "--manifest", str(manifest)]), 1, why)
            npm.assert_not_called()

    def test_valid_fixture(self):
        packages, target, *_ = bootstrap.load_npm_manifest(FIXTURE)
        self.assertIs(packages[0]["aliasLaunchers"], True)
        self.assertEqual((target["license"], target["licenseFile"]), ("MIT OR Apache-2.0", "legal/LICENSE.txt"))

    def test_new_fields_are_optional(self):
        root = copy_fixture(self, wrapper=dict(aliasLaunchers=DROP, exports=DROP, extraFiles=DROP,
                                               bins={"alpha": "bin/alpha", "beta": "bin/alpha"}),
                            license=DROP, licenseFile=DROP)
        _, target, *_ = bootstrap.load_npm_manifest(root / "packages.json")
        self.assertFalse({"license", "licenseFile"} & target.keys())

    def test_alias_launchers(self):
        shared = {"alpha": "bin/alpha", "beta": "bin/alpha"}
        for change in (dict(aliasLaunchers=1), dict(aliasLaunchers="true"), dict(bins=DROP), dict(bins=shared),
                       dict(bins={"alpha": "bin/alpha", "beta": "bin/other"}), dict(bin=DROP),
                       dict(bin="delta"),
                       dict(bins={"alpha": "bin/alpha", "Alpha": "bin/Alpha"}),
                       dict(bin="alpha", bins={"beta": "bin/beta"})):
            with self.subTest(change=change), self.assertRaises(ValueError) as error:
                bootstrap.load_npm_manifest(copy_fixture(self, wrapper=change) / "packages.json")
            self.assertIn("wrapper", str(error.exception))

    def test_alias_launchers_off_keeps_shared_launcher_rule(self):
        for bins in ({"alpha": "bin/alpha", "beta": "bin/beta"}, {"alpha": "bin/alpha", "beta": "bin/other"}):
            with self.subTest(bins=bins), self.assertRaises(ValueError):
                bootstrap.load_npm_manifest(copy_fixture(self, wrapper=dict(
                    aliasLaunchers=False, bins=bins, exports=DROP, extraFiles=DROP)) / "packages.json")
        root = copy_fixture(self, wrapper=dict(aliasLaunchers=False, bins={"alpha": "bin/alpha", "beta": "bin/alpha"}))
        bootstrap.load_npm_manifest(root / "packages.json")

    def test_valid_exports(self):
        for exports in ("./bin/alpha", {"import": "./bin/alpha", "default": "./bin/alpha"},
                        {".": {"import": ["./bin/alpha", None], "default": "./bin/alpha"}, "./a/*": "./a/*"},
                        {"./x": None}, {"./package.json": "./package.json"}):
            with self.subTest(exports=exports):
                bootstrap.load_npm_manifest(copy_fixture(self, wrapper=dict(exports=exports)) / "packages.json")

    def test_invalid_exports(self):
        for exports in (5, [], [{"a": "./b"}], {}, "a.js", "/abs", "../x", "./a/../x", "./a/./x", "./a\\b",
                        "./node_modules/x", "./", "./a//b", "./a/", "./a/b/", "./a/*/", {"./a": "./b//c"}, {"./a": "b.js"}, {"./a": "./x\\y"}, {"./a": "../x"},
                        {".": "./a", "import": "./b"}, {"import": "./a", "./b": "./c"}, {"a": "x", "./b": "./c"},
                        {"import": {"./a": "./b"}}, {"./a": {"./b": "./c"}}, {"./a": {}}, {"./a": []},
                        {"./a": 1}, {"./a": True}, {"x": "./a", "1": "./b"}, {"": "./a"}, {"a": {"b": "c"}},
                        {"./a": ["./b", "c"]}, {"./a": "./x\n"}, {"import": "./a\x00"}, {"./": 3}, {"..": "./a"}):
            with self.subTest(exports=exports), self.assertRaises(ValueError):
                bootstrap.load_npm_manifest(copy_fixture(self, wrapper=dict(exports=exports)) / "packages.json")

    def test_missing_export_target(self):
        for exports in ({"./x": "./bin/missing"}, "./skills", {"import": "./nope.js"}, {"./a": ["./bin/alpha", "./gone"]}):
            with self.subTest(exports=exports):
                self.assert_invalid(copy_fixture(self, wrapper=dict(exports=exports)), exports=exports)

    def test_invalid_extra_files(self):
        for paths in ("README.md", [], [1], [""], ["/etc/passwd"], ["../x"], ["a/../b"], ["./README.md"], ["a//b"],
                      ["a\\b"], ["skills/"], ["README.md", "README.md"], ["skills", "skills/demo"],
                      ["skills/demo", "skills"], ["package.json"], ["bin"], ["bin/alpha"], ["bin/extra/x"],
                      ["dist"], ["dist/cli.js"], ["README.md\n"], ["."], ["Package.json"], ["PACKAGE.JSON"],
                      ["package.json/foo"], ["Package.JSON/foo"], ["BIN"], ["Bin/alpha"], ["DIST"], ["Dist/cli.js"],
                      ["README.md", "readme.md"], ["skills", "Skills/demo"], ["Skills/demo", "skills"],
                      ["skills/demo/SKILL.md", "SKILLS/DEMO/skill.md"]):
            with self.subTest(paths=paths), self.assertRaises(ValueError):
                bootstrap.load_npm_manifest(copy_fixture(self, wrapper=dict(
                    extraFiles=paths, includeDist=True)) / "packages.json")

    def test_case_variants_without_collision(self):
        for paths, include_dist in ((["DIST"], False), (["README.md", "docs/readme.md"], False),
                                    (["skills", "skillset"], False), (["bin2"], False), (["Dist/x"], False)):
            with self.subTest(paths=paths):
                bootstrap.load_npm_manifest(copy_fixture(self, wrapper=dict(
                    extraFiles=paths, includeDist=include_dist)) / "packages.json")

    def test_dist_is_free_without_include_dist(self):
        bootstrap.load_npm_manifest(copy_fixture(self, wrapper=dict(extraFiles=["dist"])) / "packages.json")

    def test_extra_files_on_disk(self):
        def symlink(path, target):
            return lambda root: (root / path).symlink_to(target)

        def replace(path, link):
            def change(root):
                target = root / path
                shutil.rmtree(target) if target.is_dir() else target.unlink()
                target.symlink_to(link)
            return change
        outside = Path(self.enterContext(TemporaryDirectory()))
        (outside / "secret").write_text("secret")
        cases = {
            "missing file": (["README.md", "NOPE.md"], lambda root: None),
            "symlinked file": (["README.md"], replace("README.md", outside / "secret")),
            "symlink in directory": (["skills"], symlink("skills/demo/link", outside / "secret")),
            "symlinked directory in directory": (["skills"], symlink("skills/linked", outside)),
            "symlinked directory": (["skills"], replace("skills", outside)),
            "symlinked ancestor": (["skills/demo/SKILL.md"], replace("skills/demo", outside)),
            "fifo": (["skills"], lambda root: os.mkfifo(root / "skills/demo/pipe")),
        }
        for label, (paths, change) in cases.items():
            with self.subTest(label):
                root = copy_fixture(self, wrapper=dict(extraFiles=paths))
                change(root)
                self.assert_invalid(root, label=label)

    def test_license(self):
        for value in ("MIT", "Apache-2.0 OR MIT", "(MIT AND BSD-3-Clause)", "GPL-2.0+", "a" * 100):
            with self.subTest(value=value):
                _, target, *_ = bootstrap.load_npm_manifest(copy_fixture(self, license=value) / "packages.json")
                self.assertEqual(target["license"], value)
        for value in (1, None, ["MIT"], "", " ", " MIT", "MIT ", "MIT\n", "MIT;rm -rf", "MIT/Apache", "a" * 101,
                      "MIT\x00", "licença"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                bootstrap.load_npm_manifest(copy_fixture(self, license=value) / "packages.json")

    def test_license_file(self):
        for value in (1, None, "", "/etc/passwd", "../LICENSE", "a/../LICENSE", "legal\\LICENSE.txt", "./LICENSE",
                      "legal/", "LICENSE\n"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                bootstrap.load_npm_manifest(copy_fixture(self, licenseFile=value) / "packages.json")

    def test_license_file_on_disk(self):
        outside = Path(self.enterContext(TemporaryDirectory()))
        (outside / "LICENSE").write_text("text")
        for label, change in {
            "missing": lambda root: (root / "legal/LICENSE.txt").unlink(),
            "directory": lambda root: ((root / "legal/LICENSE.txt").unlink(), (root / "legal/LICENSE.txt").mkdir()),
            "symlink": lambda root: ((root / "legal/LICENSE.txt").unlink(), (root / "legal/LICENSE.txt").symlink_to(outside / "LICENSE")),
        }.items():
            with self.subTest(label):
                root = copy_fixture(self)
                change(root)
                self.assert_invalid(root, label=label)

    def test_reserved_ignores_new_fields(self):
        packed = []

        def npm(command):
            source = Path(command[2])
            packed.append((sorted(str(f.relative_to(source)) for f in source.rglob("*") if f.is_file()),
                           json.loads((source / "package.json").read_text())))
            record = dict(filename=f"{len(packed)}.tgz", integrity="hash", files=[])
            return CompletedProcess(command, 0, json.dumps([record]))

        lock_dir = self.enterContext(TemporaryDirectory())
        env = dict(GITHUB_REF="refs/heads/main", GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_RUN_ID="1",
                   AO_NPM_RELEASE_LOCK=str(Path(lock_dir) / "release.lock"), GITHUB_REPOSITORY="example/aliases")
        with patch.dict(os.environ, env), patch.object(publish.NpmCommand, "read", side_effect=npm), \
                patch.object(publish, "publish_batch"), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(publish.main(["reserved", "--manifest", str(FIXTURE)]), 0)
        self.assertEqual(len(packed), 7)
        for files, metadata in packed:
            self.assertEqual(files, ["README.md", "package.json"])
            self.assertFalse({"license", "exports", "bin", "optionalDependencies"} & metadata.keys())


class PackTests(unittest.TestCase):
    def assert_invalid(self, root):
        with patch.object(publish.NpmCommand, "read") as npm, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(publish.main(["check", "--manifest", str(root / "packages.json")]), 1)
            npm.assert_not_called()

    def test_wrapper_and_platforms(self):
        staged = staged_packs(self, FIXTURE)
        files, metadata = staged["@example/aliases"]
        self.assertEqual(sorted(files), ["LICENSE", "README.md", "bin/alpha", "bin/beta", "bin/gamma", "package.json",
                                         "skills/demo/SKILL.md", "skills/demo/refs/notes.md"])
        version = bootstrap.OIDC_MARKER
        self.assertEqual(metadata, {
            "name": "@example/aliases", "version": version, "repository": "git+https://github.com/example/aliases.git",
            "license": "MIT OR Apache-2.0", "bin": {alias: f"bin/{alias}" for alias in ALIASES},
            "optionalDependencies": {name: version for name in staged if name != "@example/aliases"},
            "exports": {"./launcher": "./bin/alpha", "./skills/*": "./skills/*", "./package.json": "./package.json"}})
        launcher = FIXTURE.parent / "bin/alpha"
        for alias in ALIASES:
            self.assertEqual(files[f"bin/{alias}"], (launcher.stat().st_mode & 0o7777, launcher.read_bytes()))
        self.assertEqual(files["LICENSE"][1], (FIXTURE.parent / "LICENSE").read_bytes())
        self.assertEqual(files["skills/demo/refs/notes.md"][1], b"notes\n")
        self.assertEqual(len(staged), 7)
        for name, (platform_files, platform) in staged.items():
            if name == "@example/aliases":
                continue
            with self.subTest(name):
                self.assertEqual(sorted(platform_files), ["LICENSE", "bin/alpha", "package.json"])
                self.assertEqual(platform["license"], "MIT OR Apache-2.0")
                self.assertEqual(platform_files["LICENSE"][1], (FIXTURE.parent / "legal/LICENSE.txt").read_bytes())
                self.assertEqual(platform_files["bin/alpha"][1], f"#!/bin/sh\necho {name}\n".encode())
                self.assertTrue(platform_files["bin/alpha"][0] & 0o111)
                self.assertFalse({"bin", "exports", "optionalDependencies"} & platform.keys())

    def test_license_file_fills_wrapper_without_extra_license(self):
        root = copy_fixture(self, wrapper=dict(extraFiles=["README.md", "skills"]))
        files, _ = staged_packs(self, root / "packages.json")["@example/aliases"]
        self.assertEqual(files["LICENSE"][1], (root / "legal/LICENSE.txt").read_bytes())

    def test_extra_license_in_any_case_wins(self):
        root = copy_fixture(self, wrapper=dict(extraFiles=["README.md", "License"]))
        (root / "LICENSE").rename(root / "License")
        files, _ = staged_packs(self, root / "packages.json")["@example/aliases"]
        self.assertEqual([name for name in files if name.casefold() == "license"], ["License"])
        self.assertEqual(files["License"][1], b"Wrapper licence text (from extraFiles).\n")

    def test_license_directory_collides_with_license_file(self):
        root = copy_fixture(self, wrapper=dict(extraFiles=["license"]))
        (root / "license").mkdir()
        (root / "license/MIT").write_text("text")
        self.assert_invalid(root)

    def test_without_license_fields(self):
        root = copy_fixture(self, license=DROP, licenseFile=DROP, wrapper=dict(extraFiles=["README.md"], exports=DROP))
        staged = staged_packs(self, root / "packages.json")
        files, metadata = staged["@example/aliases"]
        self.assertEqual(sorted(files), ["README.md", "bin/alpha", "bin/beta", "bin/gamma", "package.json"])
        self.assertFalse({"license", "exports"} & metadata.keys())
        self.assertEqual(sorted(staged[PLATFORM][0]), ["bin/alpha", "package.json"])

    def test_alias_launchers_off_packs_one_launcher(self):
        root = copy_fixture(self, wrapper=dict(aliasLaunchers=False, bins={"alpha": "bin/alpha", "beta": "bin/alpha"},
                                               exports=DROP, extraFiles=DROP), license=DROP, licenseFile=DROP)
        files, metadata = staged_packs(self, root / "packages.json")["@example/aliases"]
        self.assertEqual(sorted(files), ["bin/alpha", "package.json"])
        self.assertEqual(metadata["bin"], {"alpha": "bin/alpha", "beta": "bin/alpha"})

    def test_include_dist_with_extra_files(self):
        root = copy_fixture(self, wrapper=dict(includeDist=True))
        (root / "dist").mkdir()
        (root / "dist/cli.js").write_text("export {}\n")
        files, metadata = staged_packs(self, root / "packages.json")["@example/aliases"]
        self.assertIn("dist/cli.js", files)
        self.assertEqual(metadata["main"], "dist/cli.js")

    def test_pack_record_must_cover_extra_files(self):
        record = dict(filename="x.tgz", integrity="hash", files=[dict(path=p) for p in
                      ["bin/alpha", "bin/beta", "bin/gamma", "package.json", "README.md"]])
        with patch.object(publish.NpmCommand, "read", return_value=CompletedProcess([], 0, json.dumps([record]))) as npm, \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(publish.main(["check", "--manifest", str(FIXTURE)]), 1)
            self.assertEqual(npm.call_count, 1)


class Registry(ThreadingHTTPServer):
    """A read-only loopback registry serving the packed tarballs."""

    def __init__(self, batch, version):
        super().__init__(("127.0.0.1", 0), self.Handler)
        self.documents, self.files = {}, {}
        base = f"http://127.0.0.1:{self.server_port}"
        for name, (tarball, integrity) in batch.items():
            with tarfile.open(tarball) as archive:
                metadata = json.load(archive.extractfile("package/package.json"))
            data = tarball.read_bytes()
            self.files[tarball.name] = data
            dist = {"tarball": f"{base}/tarballs/{tarball.name}", "integrity": integrity,
                    "shasum": hashlib.sha1(data).hexdigest()}
            self.documents[name] = {"name": name, "dist-tags": {"latest": version},
                                    "versions": {version: {**metadata, "dist": dist}}}
        self.url = base + "/"

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = unquote(self.path.split("?")[0]).lstrip("/")
            if path.startswith("tarballs/") and path[9:] in self.server.files:
                body, kind = self.server.files[path[9:]], "application/octet-stream"
            elif path in self.server.documents:
                body, kind = json.dumps(self.server.documents[path]).encode(), "application/json"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass


@unittest.skipUnless(os.getenv("AO_TEST_REAL_NPM") == "1", "set AO_TEST_REAL_NPM=1 for real package managers")
class RealPackageManagerTests(unittest.TestCase):
    VERSION = "0.1.0"

    def pack(self, folder):
        cli = shutil.which("npm")
        self.assertIsNotNone(cli, "install npm before running real package manager tests")
        packages, target, registry, _ = bootstrap.load_npm_manifest(FIXTURE)
        npm = bootstrap.NpmCommand([cli], registry, packages)
        return packages, publish.pack(npm, packages, target, folder, False, FIXTURE.parent, self.VERSION, retry=[])

    def test_tarballs(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        packages, batch = self.pack(folder)
        with tarfile.open(batch["@example/aliases"][0]) as archive:
            modes = {m.name: m.mode for m in archive if m.isfile()}
            bodies = {m.name: archive.extractfile(m).read() for m in archive if m.isfile()}
        self.assertEqual(sorted(modes), sorted(f"package/{p}" for p in [
            "LICENSE", "README.md", "bin/alpha", "bin/beta", "bin/gamma", "package.json",
            "skills/demo/SKILL.md", "skills/demo/refs/notes.md"]))
        self.assertEqual({bodies[f"package/bin/{a}"] for a in ALIASES}, {(FIXTURE.parent / "bin/alpha").read_bytes()})
        self.assertTrue(all(modes[f"package/bin/{a}"] & 0o111 for a in ALIASES))
        assets = Path(self.enterContext(TemporaryDirectory()))
        for package in packages[1:]:
            unscoped = package["name"].split("/")[1]
            shutil.copy2(FIXTURE.parent / "platforms" / unscoped / "bin/alpha", assets / unscoped)
            (assets / unscoped).chmod(0o755)  # npm packs executables as 0755 whatever the checkout umask
        publish.check_assets(batch, packages, assets, [])

    def test_aliases_resolve_to_their_own_name(self):
        home = Path(self.enterContext(TemporaryDirectory()))
        (home / "tarballs").mkdir()
        _, batch = self.pack(home / "tarballs")
        registry = Registry(batch, self.VERSION)
        threading.Thread(target=registry.serve_forever, daemon=True).start()
        self.addCleanup(registry.server_close)
        self.addCleanup(registry.shutdown)
        env = {"HOME": str(home), "PATH": os.environ["PATH"], "CI": "true", "npm_config_update_notifier": "false",
               "npm_config_cache": str(home / "npm-cache"), "npm_config_audit": "false", "npm_config_fund": "false",
               "XDG_CACHE_HOME": str(home / "cache"), "XDG_DATA_HOME": str(home / "data"),
               "BUN_INSTALL": str(home / "bun"), "BUN_INSTALL_CACHE_DIR": str(home / "bun-cache"),
               "npm_config_fetch_retries": "0", "NO_COLOR": "1"}
        managers = {
            "npm": (["npm", "install"], ["npm", "exec", "--"]),
            "pnpm": (["pnpm", "install", "--store-dir", str(home / "pnpm-store")], ["pnpm", "exec"]),
            "bun": (["bun", "install"], ["bun", "run"]),
        }
        for manager, (install, execute) in managers.items():
            with self.subTest(manager=manager):
                if shutil.which(manager) is None:
                    self.skipTest(f"{manager} is not installed")
                project = home / manager
                project.mkdir()
                (project / "package.json").write_text(json.dumps({
                    "name": "consumer", "version": "1.0.0", "private": True,
                    "dependencies": {"@example/aliases": self.VERSION}}))
                (project / ".npmrc").write_text(f"registry={registry.url}\n")
                (project / "bunfig.toml").write_text(f'[install]\nregistry = "{registry.url}"\n')
                done = run(install, cwd=project, env=env, capture_output=True, text=True, timeout=180)
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                self.assertTrue(list((project / "node_modules").rglob("aliases-*/bin/alpha")), "no platform package")
                for alias in ALIASES:
                    for command in ([str(project / "node_modules/.bin" / alias)], [*execute, alias]):
                        done = run(command, cwd=project, env=env, capture_output=True, text=True, timeout=60)
                        self.assertEqual((done.returncode, done.stdout.strip()), (0, alias),
                                         f"{command}: {done.stdout}{done.stderr}")


if __name__ == "__main__":
    unittest.main()
