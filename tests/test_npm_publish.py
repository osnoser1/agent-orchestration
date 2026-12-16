import contextlib
import io
import json
import os
from pathlib import Path
from subprocess import CompletedProcess
import unittest
from unittest.mock import patch

from tools import npm_publish as publish
from tools.npm_bootstrap import DEFAULT_MANIFEST, OIDC_MARKER, load_npm_manifest


class PublishTests(unittest.TestCase):
    def setUp(self):
        self.names = [p["name"] for p in load_npm_manifest(DEFAULT_MANIFEST)[0]]
        self.registry = {}
        self.writes = []
        self.reads = []
        self.enterContext(patch.dict(os.environ, GITHUB_RUN_ID="123", AO_NPM_PUBLISH="",
                                     GITHUB_REF="refs/heads/main", GITHUB_EVENT_NAME="workflow_dispatch",
                                     GITHUB_REPOSITORY="swarm-ax/agent-orchestration"))
        self.enterContext(patch.object(publish.NpmCommand, "read", side_effect=self.npm))

    def npm(self, argv):
        def result(obj, code=0):
            return CompletedProcess(argv, code, json.dumps(obj), "")

        if argv[1] == "pack":
            name = json.loads((Path(argv[2]) / "package.json").read_text())["name"]
            return result([{"filename": name.split("/")[1] + ".tgz", "integrity": "hash-" + name}])
        if argv[1] == "view":
            name, version = argv[2].rsplit("@", 1)
            self.assertEqual(version, OIDC_MARKER)
            self.assertIn("--json", argv)
            self.reads.append(name)
            if name in self.registry:
                return result(self.registry[name])
            return result({"error": {"code": "E404"}}, 1)
        self.assertEqual(argv[1], "publish")
        self.assertEqual(argv[3:7], ["--provenance", "--access", "public", "--ignore-scripts"])
        self.assertEqual(argv[argv.index("--tag") + 1], "reserved")
        name = next(n for n in self.names if Path(argv[2]).stem == n.split("/")[1])
        self.writes.append(name)
        self.registry[name] = self.record(name)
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

    def test_disabled(self):
        self.assertEqual(self.invoke("release"), ["npm: disabled"])
        self.assertFalse(self.reads or self.writes)

    def test_missing_packer(self):
        os.environ["AO_NPM_PUBLISH"] = "1"
        self.assertIn("C2", self.invoke("release", 1)[-1])
        self.assertFalse(self.reads or self.writes)

    def test_lock(self):
        with patch.object(publish, "load_orch") as load:
            lock = load.return_value._file_lock
            lock.return_value = contextlib.nullcontext(False)
            self.assertIn("gh run rerun 123", self.invoke(expected=1)[-1])
            self.assertEqual(lock.call_args.args[0].name, "orchestration-release.lock")
            self.assertFalse(self.reads or self.writes)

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

    def test_ref(self):
        os.environ["GITHUB_REF"] = "refs/heads/topic"
        self.assertIn("--ref main", self.invoke(expected=1)[-1])
        self.assertFalse(self.reads or self.writes)

    def test_dry_run(self):
        from tools import repo_release
        state = dict(problems=[], notes=[], version="1.2.3", steps=[], plan=None, repo="example/repo")
        with patch.object(repo_release, "release_state", return_value=state):
            for response, expected in (((1, "variable AO_NPM_PUBLISH was not found"), "disabled (AO_NPM_PUBLISH unset)"),
                                       ((0, "1\n"), "enabled (AO_NPM_PUBLISH=1)"),
                                       ((1, "timeout"), "AO_NPM_PUBLISH unknown")):
                lines = []
                def run(command, root, response=response):
                    self.assertEqual(command, ["gh", "variable", "get", "AO_NPM_PUBLISH", "--repo", state["repo"]])
                    return response
                self.assertEqual(repo_release.cmd_release(".", False, run, perf_runs=0, out=lines.append), 0)
                self.assertIn("npm: " + expected, lines)

    def test_workflow(self):
        target = load_npm_manifest(DEFAULT_MANIFEST)[1]
        workflow = Path(".github/workflows", target["file"]).read_text()
        for value in ("environment: " + target["environment"], "group: npm-publish",
                      "refs/heads/main", "npm@latest", "vars.AO_NPM_PUBLISH != '1'",
                      "vars.AO_NPM_PUBLISH == '1'", "npm: disabled", "id-token: write", "contents: read"):
            self.assertIn(value, workflow)
        for value in ("cancel-in-progress", "secrets.", "NODE_AUTH_TOKEN"):
            self.assertNotIn(value, workflow)
