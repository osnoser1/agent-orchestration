import json
import os
import shutil
import subprocess
import tempfile
import unittest

from tests._isolation import isolate_module, run_cli
from tests._orch_test_support import CATALOG_PATH, ORCH, _Args, _write, orch

setUpModule = isolate_module


class TestAvailableCapabilitiesErrors(unittest.TestCase):
    def test_broken_or_empty_capabilities_json_is_an_error(self):
        tmp = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, tmp)
        for name, text, why in (("bad.json", '{"providers":[', "not valid JSON"),
                                ("empty.json", '{"providers":[]}', "no provider that can run a child task")):
            path = os.path.join(tmp, name)
            _write(path, text)
            a = _Args(available="@" + path)
            self.assertIn(why, orch._expand_available(a))


class TestAvailableFile(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.assets = os.path.join(self.dir, "assets.yaml")
        self.ledger = os.path.join(self.dir, "ledger.jsonl")
        _write(self.assets, "version: 1\nproviders:\n  - id: claudeAgent_secondary_01\n    status: ok\n  - id: codex\n    status: ok\n")

    def cli(self, *args):
        proc = run_cli(ORCH, *args, "--assets", self.assets, "--catalog", CATALOG_PATH, "--now", "2026-11-20T21:00:00Z",
                       capture_output=True, text=True, cwd=self.dir)
        return proc.returncode, proc.stdout

    def avail_file(self, text, name="avail.txt"):
        path = os.path.join(self.dir, name)
        _write(path, text)
        return "@" + path

    def test_available_file_for_select_escalate_and_launch(self):
        avail = self.avail_file("# discovery\ncodex:gpt-6-2-sol, claude:claude-opus-5-5  # inline note\n\n\nantigravity:gemini-4-neon\n")
        rc, out = self.cli("select", "--complexity", "standard", "--risk", "low", "--available", avail)
        self.assertEqual(rc, 0, out)
        self.assertEqual(out.strip().splitlines()[-1], self.cli("select", "--complexity", "standard", "--risk", "low", "--available",
                                                                "codex:gpt-6-2-sol,claude:claude-opus-5-5,antigravity:gemini-4-neon")[1].strip().splitlines()[-1])
        rc, out = self.cli("escalate", "--role", "implementer", "--ref", "PR-1", "--current", "codex:gpt-6-2-sol@medium", "--cause", "rework",
                           "--complexity", "standard", "--risk", "low", "--available", avail, "--ledger", self.ledger)
        self.assertEqual(rc, 0, out)
        self.assertIn("escalate: implementer codex/gpt-6-2-sol @ medium -> ", out)
        _write(os.path.join(self.dir, "brief.md"), "GOAL: ship it.\n")
        _write(os.path.join(self.dir, "t.launch.yaml"),
               "version: 1\nrole: orchestrator\ntitle: t\nrepo: o/r\nbrief: brief.md\n"
               "rubric: {size: 2, uncertainty: 1, deps: 2, consequences: 1, verification: 1, coordination: 2}\nladder: auto\n"
               "workspace: {strategy: worktree, base: origin/main, children: shared}\n")
        rc, out = self.cli("launch", os.path.join(self.dir, "t.launch.yaml"), "--available", avail, "--no-probe")
        self.assertEqual(rc, 0, out)
        self.assertNotIn("available:", out)

    def test_unreadable_available_file_names_the_path(self):
        missing = os.path.join(self.dir, "nope.txt")
        for cmd in (("select", "--complexity", "standard", "--risk", "low"), ("check",)):
            rc, out = self.cli(*cmd, "--available", "@" + missing)
            self.assertEqual(rc, 1, out)
            lines = out.strip().splitlines()
            self.assertEqual(lines[0], f"error: --available file {missing} is not readable")
            self.assertTrue(lines[-1].startswith("error: 1 problem(s); action: fix --available "), lines)
            self.assertTrue(lines[-1].endswith(f"and rerun {cmd[0]}"), lines)


class TestAvailableCapabilitiesFile(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.assets = os.path.join(self.dir, "assets.yaml")
        self.ledger = os.path.join(self.dir, "ledger.jsonl")
        _write(self.assets, "version: 1\nproviders:\n  - id: claudeAgent\n    status: ok\n  - id: codex\n    status: ok\n")

    def cli(self, *args):
        extra = [] if args[0] == "log" else ["--catalog", CATALOG_PATH]
        p = run_cli(ORCH, *args, "--assets", self.assets, *extra, "--now", "2026-11-20T21:00:00Z",
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True, cwd=self.dir)
        return p.returncode, p.stdout

    def test_available_reads_t3_capabilities_json(self):
        caps = {
            "providers": [
                {"providerInstanceId": "codex", "canRunChildTask": True, "models": [{"id": "gpt-6-2-sol"}, {"id": "gpt-6-luna"}]},
                {"providerInstanceId": "disabled-p", "canRunChildTask": True, "disabled": True, "models": [{"id": "gpt-6-2-sol"}]},
                {"providerInstanceId": "no-child", "canRunChildTask": False, "models": [{"id": "claude-opus-5-5"}]},
                {"providerInstanceId": "empty-m", "canRunChildTask": True, "models": []},
            ]
        }
        caps_path = os.path.join(self.dir, "caps.json")
        _write(caps_path, json.dumps(caps))
        rc, out = self.cli("select", "--complexity", "standard", "--risk", "low", "--available", "@" + caps_path)
        self.assertEqual(rc, 0, out)
        self.assertIn("codex/gpt-6-2-sol", out)
        self.assertNotIn("claude-opus-5-5", out)
