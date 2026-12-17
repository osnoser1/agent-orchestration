from concurrent.futures import ThreadPoolExecutor
import contextlib
import io
import json
import os
from pathlib import Path
import random
import string
from subprocess import CompletedProcess, TimeoutExpired, run
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from tests.fixtures.npm_bootstrap.publish_payloads import BYPASS_PAYLOADS, BYPASS_SECRETS, PUT_PATH
from tools import npm_publish as publish
from tools.npm_bootstrap import DEFAULT_MANIFEST, OIDC_MARKER, load_npm_manifest


class PackCases:
    fail_at = None
    failure = "E403"
    stderr_only = False
    store_then_fail = False
    failure_summary = ""

    def setUp(self):
        self.now = 0
        self.enterContext(patch("tools.npm_bootstrap.monotonic", side_effect=lambda: self.now))
        self.enterContext(patch("tools.npm_bootstrap.sleep", side_effect=self.advance))
        self.names = [p["name"] for p in load_npm_manifest(DEFAULT_MANIFEST)[0]]
        self.registry = {}
        self.writes = []
        self.reads = []
        self.dry_packs = []
        self.lock = Path(self.enterContext(TemporaryDirectory())) / "orchestration-release.lock"
        self.enterContext(patch.dict(os.environ, GITHUB_RUN_ID="123", AO_NPM_PUBLISH="",
                                     AO_NPM_RELEASE_LOCK=str(self.lock),
                                     GITHUB_REF="refs/heads/main", GITHUB_EVENT_NAME="workflow_dispatch",
                                     GITHUB_REPOSITORY="swarm-ax/agent-orchestration"))
        self.enterContext(patch.object(publish.NpmCommand, "read", side_effect=self.npm))

    def advance(self, seconds):
        self.now += seconds

    def npm(self, argv, *, timeout=None):
        def result(obj, code=0):
            return CompletedProcess(argv, code, json.dumps(obj), "")

        if argv[1] == "pack":
            self.assertIn("--ignore-scripts", argv)
            name = json.loads((Path(argv[2]) / "package.json").read_text())["name"]
            record = {"filename": name.split("/")[1] + ".tgz", "integrity": "hash-" + name}
            if "--dry-run" in argv:
                self.dry_packs.append(name)
            else:
                (Path(argv[argv.index("--pack-destination") + 1]) / record["filename"]).touch()
            return result({name: record} if self.keyed else [record])
        if argv[1] == "view":
            name, version = argv[2].rsplit("@", 1)
            self.assertEqual(version, OIDC_MARKER)
            self.assertIn("--json", argv)
            self.reads.append(name)
            if name in self.registry:
                return result([self.registry[name]] if self.keyed else self.registry[name])
            return result({"error": {"code": "E404"}}, 1)
        self.assertEqual(argv[1], "publish")
        self.assertEqual(argv[3:7], ["--provenance", "--access", "public", "--ignore-scripts"])
        self.assertEqual(argv[argv.index("--tag") + 1], "reserved")
        name = next(n for n in self.names if Path(argv[2]).stem == n.split("/")[1])
        self.assertTrue(Path(argv[2]).is_file())
        if len(self.writes) == self.fail_at:
            if self.stderr_only:
                return CompletedProcess(argv, 1, "", f"npm error code {self.failure}\n")
            return result({"error": {"code": self.failure, "summary": self.failure_summary}}, 1)
        self.writes.append(name)
        self.registry[name] = self.record(name)
        if self.store_then_fail:
            return result({"error": {"code": "E403"}}, 1)
        return result({})

    def record(self, name):
        return {"version": OIDC_MARKER, "dist-tags": {"reserved": OIDC_MARKER, "latest": "0.0.0"},
                "dist": {"integrity": "hash-" + name, "attestations": {
                    "provenance": {"predicateType": "https://slsa.dev/provenance/v1"}}}}

    def invoke(self, mode="reserved", expected=0):
        with contextlib.redirect_stdout(io.StringIO()) as output:
            code = publish.main([mode])
        lines = output.getvalue().splitlines()
        self.assertEqual(code, expected, lines)
        if expected:
            self.assertEqual(sum(line.startswith("action: ") for line in lines), 1)
        return lines

    def test_check(self):
        self.assertEqual(len(self.invoke("check")), 7)
        self.assertFalse(self.reads or self.writes)

    def test_partial_failure(self):
        self.fail_at = 0
        self.assertIn("action: python3 tools/npm_bootstrap.py --apply --renew-trust", self.invoke(expected=1)[0])
        self.failure = "E503"
        self.assertIn("gh run rerun 123", self.invoke(expected=1)[0])
        self.fail_at = 3
        self.assertIn("gh run rerun 123", self.invoke(expected=1)[0])
        self.assertEqual(len(self.writes), 3)
        for self.failure in ("E401", "E403", "E404", "ENEEDAUTH"):
            self.assertIn("--renew-trust", self.invoke(expected=1)[0])
        self.fail_at = None
        self.assertEqual(len(self.invoke()), 7)
        self.assertCountEqual(self.writes, self.names)

    def test_stored_before_error(self):
        self.store_then_fail = True
        self.assertEqual(len(self.invoke()), len(self.names))
        self.assertEqual(self.writes, self.names)

    def test_verify(self):
        with patch.object(publish, "load_orch") as lock, patch.dict(os.environ, {}, clear=True):
            self.assertIn("not reserved yet", self.invoke("verify")[0])
            self.assertEqual(self.reads, self.names)
            self.assertEqual(self.dry_packs, self.names)
            self.registry[self.names[-1]] = self.record("wrong")
            self.assertIn("integrity mismatch", self.invoke("verify", 1)[-1])
            self.registry = {name: self.record(name) for name in self.names}
            self.assertEqual(len(self.invoke("verify")), 7)
            lock.assert_not_called()
            self.assertFalse(self.writes)

    def test_resume(self):
        self.registry[self.names[0]] = self.record(self.names[0])
        self.assertEqual(len(self.invoke()), 7)
        self.assertCountEqual(self.writes, self.names[1:])
        self.assertCountEqual(self.reads[-7:], self.names)
        self.writes.clear()
        self.invoke()
        self.assertFalse(self.writes)

    def test_mismatch_precedes_all_writes(self):
        self.registry[self.names[-1]] = self.record("wrong")
        self.assertIn("integrity", self.invoke(expected=1)[-1])
        self.assertFalse(self.writes)

    def test_verification(self):
        for key in ("attestations", "reserved", "latest"):
            with self.subTest(key=key):
                record = self.record(self.names[0])
                if key == "attestations":
                    del record["dist"][key]
                else:
                    record["dist-tags"][key] = "0.0.0" if key == "reserved" else OIDC_MARKER
                self.registry[self.names[0]] = record
                self.assertIn("npm view", self.invoke(expected=1)[-1])

    def test_missing_provenance_after_publish(self):
        def unproven(name):
            record = PublishTests.record(self, name)
            record["dist"].pop("attestations")
            return record

        with patch.object(self, "record", side_effect=unproven):
            self.assertIn("provenance", self.invoke(expected=1)[-1])
        self.assertCountEqual(self.writes, self.names)


class KeyedPackTests(PackCases, unittest.TestCase):
    keyed = True


class PublishDiagnosticTests(unittest.TestCase):
    def render(self, code, *, summary=None, stderr=""):
        npm = publish.NpmCommand(["npm"], "http://localhost/", [])
        batch = {"@scope/pkg": (Path("package.tgz"), "digest")}
        output = CompletedProcess([], 1, json.dumps({"error": {"code": code, "summary": summary}})
                                  if summary is not None else "", stderr)
        with patch.object(npm, "read", return_value=output), patch.object(publish, "check_latest"), patch.object(
                publish, "verified", return_value=False), self.assertRaises(publish.Hold) as caught:
            publish.publish_batch(npm, batch, "1.2.3", ["retry"], [], 1)
        return caught.exception.reason

    def test_json_summary_does_not_echo_registry_payloads(self):
        for label, payload in {**BYPASS_PAYLOADS, "PUT path": "Forbidden: access denied"}.items():
            path = PUT_PATH if label == "PUT path" else "package"
            with self.subTest(payload=label):
                line = self.render("E403", summary=f"403 Forbidden - PUT https://example.test/{path} - {payload}")
                self.assertEqual([secret for secret in BYPASS_SECRETS if secret in line], [])
                self.assertIn("npm error code E403 | 403 Forbidden - PUT @scope/pkg - ", line)

    def test_captured_npm_first_lines(self):
        fixtures = Path(__file__).parent / "fixtures/npm_bootstrap/npm-publish-errors.json"
        samples = json.loads(fixtures.read_text())
        rejected = "authorization or trusted publisher rejected"
        otp = "two-factor authentication (OTP) required"
        expected = {
            "e403-conflict": ("403 Forbidden", "version already published", True),
            "e409-conflict": ("409 Conflict", "other npm error", False),
            "e403-permission": ("403 Forbidden", rejected, False),
            "e403-trusted-publisher": ("403 Forbidden", rejected, False),
            "e403-otp": ("403 Forbidden", otp, False),
            "e403-scope": ("403 Forbidden", "no access to the package scope", False),
            "e404": ("404 Not Found", "other npm error", False),
            "e401": ("401 Unauthorized", rejected, False),
            "e401-otp-challenge": ("", otp, False),
        }
        for version, records in samples.items():
            for record in records:
                code = record["code"]
                status, category, conflict = expected[record["case"]]
                shown = f"{status} - " if status else ""
                stdout = json.dumps({"error": {"code": code, "summary": record["summary"]}})
                stderr = f"npm error code {code}\n{record['stderr_first']}\n"
                for stream, output in (("json", CompletedProcess([], 1, stdout, "")),
                                       ("stderr", CompletedProcess([], 1, "", stderr))):
                    with self.subTest(npm=version, case=record["case"], stream=stream):
                        self.assertEqual(publish.error_code(output), code)
                        raw = publish.publish_error_line(output, code)
                        self.assertEqual(publish.publish_diagnostic("@scope/pkg", code, raw),
                                         (conflict, f"{shown}PUT @scope/pkg - {category}"))

    def test_diagnostic_never_copies_generated_registry_text(self):
        rng = random.Random(1088)
        templates = (
            "403 Forbidden - PUT https://example.test/pkg%2fnpm_{token} - Forbidden",
            "403 Forbidden - PUT https://example.test/pkg - Bearer%20{token} ghp%5F{token}",
            "403 Forbidden - PUT https://example.test/pkg - ^[]8;;https://example.test/login/{token}^[\\click",
            "403 Forbidden - PUT https://example.test/pkg - Bearer \"{token}\nnext",
            "403 Forbidden - PUT https://example.test/pkg - token='{token}\nnext",
            "403 Forbidden - PUT https://example.test/pkg - Bearer\u2028{token}",
            "403 Forbidden - PUT https://example.test/pkg - Bearer\r{token}",
            "403 Forbidden - PUT https://example.test/pkg - github_pat_{token}",
            "403 Forbidden - PUT https://example.test/pkg - {token}",
            "403 {token} - PUT https://example.test/pkg - Forbidden",
        )
        for _ in range(12):
            token = "".join(rng.choices(string.ascii_letters, k=15))
            for template in templates:
                line = self.render("E403", summary=template.format(token=token))
                self.assertNotIn(token, line)
                self.assertNotIn("example.test", line)

    def test_publish_error_reads_ansi_stderr(self):
        stderr = ("\x1b[31mnpm error code E403\x1b[0m\n"
                  "\x1b[31mnpm error 403\x1b[0m 403 Forbidden - PUT https://example.test/pkg"
                  " - No matching trusted publisher configuration found\n")
        line = self.render("E403", stderr=stderr)
        self.assertEqual(line, "publish failed for @scope/pkg | npm error code E403"
                               " | 403 Forbidden - PUT @scope/pkg - authorization or trusted publisher rejected")


class PublishTests(PackCases, unittest.TestCase):
    def test_release_lock_locations_and_contention(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, XDG_STATE_HOME=str(root / "state"),
                                     GIT_CEILING_DIRECTORIES=str(root.parent)))
        os.environ.pop("AO_NPM_RELEASE_LOCK", None)
        checkout = root / "checkout"
        checkout.mkdir()
        run(["git", "init", "--quiet", str(checkout)], check=True, capture_output=True)
        entered, finish = Event(), Event()

        def write(*args):
            entered.set()
            self.assertTrue(finish.wait(10), "test did not release writer")

        for cwd, expected in (
            (root, root / "state/agent-orchestration/orchestration-release.lock"),
            (checkout, checkout / ".git/orchestration-release.lock"),
            (checkout, checkout / "custom/shared.lock"),
        ):
            with self.subTest(lock=expected), contextlib.chdir(cwd):
                if expected.name == "shared.lock":
                    os.environ["AO_NPM_RELEASE_LOCK"] = "custom/shared.lock"
                entered.clear()
                finish.clear()
                with ThreadPoolExecutor(max_workers=1) as worker, patch.object(publish, "publish_batch", write):
                    first = worker.submit(publish.main, ["reserved"])
                    try:
                        self.assertTrue(entered.wait(10), "first writer did not acquire the lock")
                        self.assertTrue(expected.is_file())
                        self.assertIn("release lock busy", self.invoke(expected=1)[0])
                    finally:
                        finish.set()
                    self.assertEqual(first.result(timeout=10), 0)
                    self.assertEqual(publish.main(["reserved"]), 0)

    keyed = False

    def test_disabled(self):
        self.assertEqual(self.invoke("release"), ["npm: disabled"])
        self.assertFalse(self.reads or self.writes)

    def test_timeout(self):
        with patch("tools.npm_bootstrap.monotonic", side_effect=[0, 0, 600]):
            self.assertIn("gh run rerun 123 | registry propagation timed out", self.invoke(expected=1)[-1])

    def test_auth_deadline_before_first_read(self):
        self.fail_at = 0
        self.failure_summary = "Forbidden: Bearer npm_PrivateFixture"
        with patch("tools.npm_bootstrap.monotonic", side_effect=[0, 0, 600]):
            line = self.invoke(expected=1)[0]
        self.assertIn("registry propagation timed out", line)
        self.assertIn(f"last publish error: npm error code E403 | PUT {self.names[0]}"
                      " - authorization or trusted publisher rejected", line)
        self.assertNotIn("npm_PrivateFixture", line)
        self.assertNotIn("--renew-trust", line)
        self.assertEqual(self.reads, self.names)

    def test_last_read_at_deadline(self):
        def visible(name, remaining):
            self.assertGreater(remaining, 0)
            return self.now == 3

        publish.wait_for_registry(self.names[:1], 3, ["retry"], visible)
        self.assertEqual(self.now, 3)

    def test_auth_readback_inconclusive(self):
        self.fail_at = 0
        self.failure_summary = "Forbidden: https://registry.example.com/-/v1/done?token=fixture"
        with patch.object(publish, "view", side_effect=[None] * len(self.names) + [TimeoutExpired("npm", 1)]):
            line = self.invoke(expected=1)[0]
        self.assertIn("gh run rerun 123", line)
        self.assertIn(f"last publish error: npm error code E403 | PUT {self.names[0]}"
                      " - authorization or trusted publisher rejected", line)
        self.assertNotIn("registry.example.com", line)
        self.assertNotIn("--renew-trust", line)

    def test_reserved_timeout_excludes_resolved_publish_error(self):
        first, second = self.names[:2]
        npm = self.npm

        def scripted_npm(argv, *, timeout=None):
            result = npm(argv, timeout=timeout)
            if argv[1] == "publish":
                if self.writes == [first]:
                    return CompletedProcess(argv, 1, "", "npm error code E403\nnpm error 403 original error")
                if self.writes == [first, second]:
                    del self.registry[second]
            return result

        with patch.object(publish.NpmCommand, "read", side_effect=scripted_npm):
            line = self.invoke(expected=1)[0]
        self.assertIn(f"registry propagation timed out for {second}", line)
        self.assertNotIn("last publish error", line)
        self.assertNotIn("original error", line)

    def test_latest_semver(self):
        npm = publish.NpmCommand(["npm"], "http://localhost/", [])
        for latest in ("1.2.10", "1.3.0-rc.1", "2.0.0-alpha+build", "invalid", ""):
            result = CompletedProcess([], 0, f"latest: {latest}\n")
            with self.subTest(latest=latest), patch.object(npm, "read", return_value=result):
                with self.assertRaises(publish.Hold):
                    publish.check_latest(npm, self.names[0], "1.2.9")
        for latest in ("1.2.9-rc.2", "1.2.9+build", "1.2.8"):
            result = CompletedProcess([], 0, f"latest: {latest}\nlatest-foo: 9.9.9\n")
            with patch.object(npm, "read", return_value=result):
                publish.check_latest(npm, self.names[0], "1.2.9")

    def test_release_shapes(self):
        name = self.names[0]
        record = self.record(name)
        record.update(version="1.2.3", **{"dist-tags": {"latest": "1.2.3"}})
        npm = publish.NpmCommand(["npm"], "http://localhost/", [])
        for data in (record, [record]):
            with patch.object(publish, "view", return_value=data):
                self.assertTrue(publish.verified(npm, name, "hash-" + name, "1.2.3"))

    def test_malformed_view(self):
        for data in ([], [{}, {}], {"version": "0.0.0"}, [None]):
            with patch.object(publish, "view", return_value=data):
                self.assertIn("npm view", self.invoke(expected=1)[0])
        self.assertFalse(self.writes)

    def test_bad_pack(self):
        for data in ([], {"other": {"filename": "x", "integrity": "hash"}},
                     [{"name": "other", "filename": "x", "integrity": "hash"}],
                     [{"filename": "", "integrity": "hash"}]):
            with patch.object(publish.NpmCommand, "read", return_value=CompletedProcess([], 0, json.dumps(data))):
                self.invoke("check", 1)

    def test_lock(self):
        with patch.object(publish, "load_orch") as load:
            lock = load.return_value._file_lock
            lock.return_value = contextlib.nullcontext(False)
            self.assertIn("gh run rerun 123", self.invoke(expected=1)[-1])
            self.assertEqual(lock.call_args.args[0], self.lock)
            self.assertFalse(self.reads or self.writes)

    def test_custom_bootstrap_command(self):
        packages, target, registry, age = load_npm_manifest(DEFAULT_MANIFEST)
        target["bootstrap_command"] = ["orch", "npm", "bootstrap"]
        self.fail_at = 0
        with patch.object(publish, "load_npm_manifest", return_value=(packages, target, registry, age)):
            for self.failure in ("E401", "E403", "E404", "ENEEDAUTH"):
                with self.subTest(failure=self.failure):
                    self.writes.clear()
                    self.registry.clear()
                    line = self.invoke(expected=1)[0]
                    self.assertTrue(line.startswith("action: orch npm bootstrap --apply --renew-trust | "), line)
            self.failure = "E503"
            self.assertIn("gh run rerun 123", self.invoke(expected=1)[0])

    def test_custom_refs(self):
        packages, target, registry, age = load_npm_manifest(DEFAULT_MANIFEST)
        target.update(branch="trunk", tag_pattern="rel-*", enable_switch="TEST_RELEASE")
        with patch.object(publish, "load_npm_manifest", return_value=(packages, target, registry, age)):
            self.assertIn("--ref trunk", self.invoke(expected=1)[0])
            os.environ.update(TEST_RELEASE="1")
            self.assertIn("unexpected release tag", self.invoke("release", 1)[0])
            os.environ.update(GITHUB_REF="refs/tags/rel-1")
            self.assertIn("unexpected release version", self.invoke("release", 1)[0])

    def test_ref(self):
        for key in ("GITHUB_REF", "GITHUB_REPOSITORY", "GITHUB_EVENT_NAME"):
            with self.subTest(key=key), patch.dict(os.environ, {key: "wrong"}):
                self.assertIn("--ref main", self.invoke(expected=1)[-1])
                self.assertFalse(self.reads or self.writes)

    def test_dry_run(self):
        from tools import repo_release
        state = dict(problems=[], notes=[], version="1.2.3", steps=[], plan=None, repo="example/repo")
        with patch.object(repo_release, "release_state", return_value=state):
            for response, expected in (((1, "variable AO_NPM_PUBLISH was not found"), "disabled (AO_NPM_PUBLISH unset)"),
                                       ((0, "1\n"), "enabled (AO_NPM_PUBLISH=1)"),
                                       ((0, "0"), "disabled (AO_NPM_PUBLISH != 1)"),
                                       ((1, "timeout"), "AO_NPM_PUBLISH unknown")):
                lines = []
                def run(command, root, response=response):
                    self.assertEqual(command, ["gh", "variable", "get", "AO_NPM_PUBLISH", "--repo", state["repo"]])
                    return response
                self.assertEqual(repo_release.cmd_release(".", False, run, perf_runs=0, out=lines.append), 0)
                self.assertIn("npm: " + expected, lines)

    def test_publish_auth_on_stderr(self):
        self.fail_at = 0
        self.stderr_only = True
        for self.failure in ("E404", "E401"):
            self.assertIn("--renew-trust", self.invoke(expected=1)[0])

    def test_pipe_diagnostics(self):
        for code, wait, timeout in (("E404", "Authenticate your account at:\nhttps://example.test/login\n", True),
                                    ("E404", "", False), ("EOTP", "", True)):
            with self.subTest(code=code, wait=wait):
                stderr = wait + f"npm error code {code} Bearer secret otp 123456\n"
                result = CompletedProcess([], 1, "", stderr)
                with patch.object(publish.NpmCommand, "read", return_value=result):
                    failure = " ".join(self.invoke("check", 1))
                self.assertIn("npm error code " + code, failure)
                self.assertEqual("2FA approval expired" in failure, timeout)
                self.assertNotRegex(failure, r"(?i)https?://|bearer|secret|123456")
        result = CompletedProcess([], 1, "npm error code E501\nnpm error code E502\n",
                                  "npm error code E503\nnpm error code E504\n")
        with patch.object(publish.NpmCommand, "read", return_value=result):
            self.assertEqual(" ".join(self.invoke("check", 1)).count("npm error code"), 3)

    def test_workflow(self):
        target = load_npm_manifest(DEFAULT_MANIFEST)[1]
        branch, pattern = target["branch"], target["tag_pattern"]
        root = Path(".github/workflows")
        loader = publish.load_orch().load_yaml
        workflow = loader((root / target["file"]).read_text())
        pack = loader((root / "npm-pack.yml").read_text())
        disabled, job = (workflow["jobs"][name] for name in ("disabled", "publish"))
        self.assertEqual(disabled["permissions"], {})
        self.assertEqual(disabled["if"], "github.event_name == 'release' && vars.AO_NPM_PUBLISH != '1'")
        self.assertEqual(disabled["steps"][0]["run"], "echo 'npm: disabled'")
        self.assertEqual(job["if"], "(github.event_name == 'workflow_dispatch' && inputs.mode == 'reserved' "
                         f"&& github.ref == 'refs/heads/{branch}') || (github.event_name == 'release' && "
                         f"vars.AO_NPM_PUBLISH == '1' && startsWith(github.ref, 'refs/tags/{pattern[:-1]}'))")
        self.assertEqual(job["environment"], target["environment"])
        self.assertEqual(job["concurrency"], {"group": "npm-publish"})
        self.assertEqual(job["permissions"], {"contents": "read", "id-token": "write"})
        self.assertEqual(job["steps"][1]["run"], f"git merge-base --is-ancestor HEAD refs/remotes/origin/{branch}")
        self.assertEqual(workflow["on"], {
            "workflow_dispatch": {"inputs": {"mode": {"type": "choice", "required": True, "options": ["reserved"]}}},
            "release": {"types": ["published"]}})
        self.assertEqual(pack["on"], {"schedule": [{"cron": "17 5 * * 2"}], "pull_request": {"paths": [
            "engine/npm/**", "tools/npm_*.py", "tests/test_npm_*.py", "tests/fixtures/npm_bootstrap/**",
            "tests/fixtures/npm_consumer/**", "tools/repo_markdown.py", "tools/repo_common.py",
            ".nvmrc", ".github/workflows/npm-*.yml"]}})
        self.assertEqual([list(step) for step in job["steps"]], [
            ["uses", "with"], ["name", "run"], ["uses", "with"], ["run"], ["name", "env", "run"]])
        self.assertEqual(job["steps"][0]["with"], {"persist-credentials": False, "fetch-depth": 0})
        for document in (workflow, pack):
            self.assertEqual(document["permissions"], {"contents": "read"})
            for name, settings in document["jobs"].items():
                if name != "publish":
                    self.assertNotIn("id-token", settings.get("permissions", {}))
                for step in settings["steps"]:
                    self.assertNotIn("${{", step.get("run", ""))
            for value in ("secrets.", "NODE_AUTH_TOKEN"):
                self.assertNotIn(value, str(document))
        for steps in (job["steps"], pack["jobs"]["pack"]["steps"]):
            self.assertTrue(steps[0]["uses"].startswith("actions/checkout@"))
            self.assertIs(steps[0]["with"]["persist-credentials"], False)
            self.assertIn("npm install --global npm@latest --ignore-scripts", [s.get("run") for s in steps])
        commands = [step.get("run") for step in pack["jobs"]["pack"]["steps"]]
        self.assertIn("python3 -m tools.npm_publish check", commands)
        self.assertEqual(commands.count("AO_TEST_REAL_NPM=1 python3 -m unittest tests.test_npm_release "
                                        "tests.test_npm_consumer.RealNpmTests"), 2)
        self.assertIn("npm install --global npm@11 --ignore-scripts", commands)
