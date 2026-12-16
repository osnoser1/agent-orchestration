import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "engine/npm/packages.json"
FAKE = Path(__file__).parent / "fixtures/npm_bootstrap/cli.py"
BASE = "@swarm-ax/agent-orchestration"
TARGETS = ("linux-x64-gnu", "linux-x64-musl", "linux-arm64-gnu", "linux-arm64-musl",
           "darwin-arm64", "darwin-x64")
NAMES = (BASE, *(f"{BASE}-{target}" for target in TARGETS))
TRUST = {"type": "github", "repository": "swarm-ax/agent-orchestration",
         "file": "npm-publish.yml", "environment": "npm-release",
         "id": "test-id", "permissions": ["createPackage"]}


class BootstrapTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name in ("gh", "npm", "npx"):
            executable = self.home / name
            executable.write_text(f"#!{sys.executable}\n" + FAKE.read_text())
            executable.chmod(0o755)
        self.registry = self.home / "registry.json"
        self.set_registry()

    def set_registry(self, packages=None, **kwargs):
        self.registry.write_text(json.dumps({
            "packages": packages or {}, "environment": False, "reservations": {}, **kwargs,
        }))

    def bootstrap(self, *args, npm_command="npm"):
        env = {**os.environ, "HOME": str(self.home),
               "PATH": str(self.home),
               "npm_config_offline": "true", "npm_config_registry": "http://127.0.0.1:9"}
        for key in ("T3CODE_THREAD_ID", "T3CODE_SESSION_ID", "CODEX_THREAD_ID",
                    "AO_NPM_PACKAGES_MANIFEST", "AO_NPM_COMMAND"):
            env.pop(key, None)
        if npm_command is not None:
            env["AO_NPM_COMMAND"] = npm_command
        program = "from tools.npm_bootstrap import main; import sys; sys.exit(main(sys.argv[1:]))"
        result = subprocess.run([sys.executable, "-c", program, *args], env=env, cwd=ROOT,
                                text=True, capture_output=True, timeout=15)
        calls_path = self.home / "calls.jsonl"
        self.invocations = [json.loads(line) for line in calls_path.read_text().splitlines()] \
            if calls_path.exists() else []
        self.calls = [["npm", *cmd[3:]] if cmd[0] == "npx" else cmd for cmd in self.invocations]
        self.writes = [cmd for cmd in self.calls if cmd[:2] == ["npm", "publish"]
                       or cmd[:3] == ["npm", "trust", "github"]
                       or (cmd[0] == "gh" and "--method" in cmd)]
        self.state = json.loads(self.registry.read_text())
        self.plan = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
        return result

    def assert_ok(self, result):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_fresh(self):
        self.assert_ok(self.bootstrap("--apply", npm_command=None))
        self.assertTrue(all(cmd[:3] == ["npx", "-y", "npm@latest"]
                            for cmd in self.invocations if cmd[0] != "gh"))
        self.assertEqual(list(self.state["reservations"]), list(NAMES))
        self.assertEqual(self.state["packages"], dict.fromkeys(NAMES, [TRUST]))
        self.assertTrue(self.state["environment"])
        self.assertEqual(len(self.writes), 15)
        self.assertEqual([c[3] for c in self.calls if c[:3] == ["npm", "trust", "list"]],
                         list(NAMES))
        for name, target in zip(NAMES, (None, *TARGETS)):
            package = self.state["reservations"][name]
            expected = {"name": name, "version": "0.0.0"}
            if target:
                system, cpu, *libc = target.split("-")
                expected.update(os=[system], cpu=[cpu])
                if libc:
                    expected["libc"] = ["glibc" if libc == ["gnu"] else "musl"]
            self.assertEqual(package, expected)

    def test_partial(self):
        self.set_registry({NAMES[0]: [TRUST], NAMES[1]: [], NAMES[2]: []}, environment=True)
        self.assert_ok(self.bootstrap("--apply"))
        self.assertEqual(list(self.state["reservations"]), list(NAMES[3:]))
        self.assertEqual(self.state["packages"], dict.fromkeys(NAMES, [TRUST]))
        self.assertEqual(len(self.writes), 10)
        (self.home / "calls.jsonl").unlink()
        self.assert_ok(self.bootstrap("--apply"))
        self.assertEqual(self.writes, [])

    def test_mismatch(self):
        self.set_registry({NAMES[-1]: [{**TRUST, "environment": "other"}]})
        result = self.bootstrap("--apply")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.writes, [])
        self.assertEqual(self.plan[-1]["trusted_publisher"], "mismatch")
        self.assertIn("hold", self.plan[-1]["action"])
        self.assertIn(f"npm trust list {NAMES[-1]}", result.stdout.splitlines()[-1])

    def test_logged_out(self):
        self.set_registry(logged_out=True)
        result = self.bootstrap("--apply")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.invocations, [["npm", "whoami", "--json"]])
        self.assertEqual(result.stdout.strip(), "need: npm login --auth-type=web")

    def test_invalid_npm_command_stops_before_authentication(self):
        result = self.bootstrap("--apply", npm_command="'unclosed")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.invocations, [])
        self.assertIn("hold: invalid AO_NPM_COMMAND quoting | next: env AO_NPM_COMMAND=",
                      result.stdout)

    def test_web_2fa(self):
        self.set_registry(two_factor=True)
        result = self.bootstrap("--apply")
        self.assert_ok(result)
        self.assertEqual([line for line in result.stdout.splitlines() if line.startswith("need:")],
                         ["need: npm-2fa https://www.npmjs.com/auth/otp/test-challenge"])

    def test_dry_run(self):
        self.set_registry({NAMES[0]: [TRUST], NAMES[1]: []})
        self.assert_ok(self.bootstrap())
        self.assertEqual(self.writes, [])
        self.assertEqual(self.plan, [
            {"name": name, "exists_on_npm": i < 2,
             "trusted_publisher": "present" if i == 0 else "absent",
             "action": ["skip", "configure-trust"][i] if i < 2
             else "publish-placeholder-and-configure-trust"}
            for i, name in enumerate(NAMES)
        ])

    def test_manifest_override(self):
        path = self.home / "custom.json"
        path.write_text(MANIFEST.read_text().replace("@swarm-ax/", "@fixture/"))
        self.assert_ok(self.bootstrap("--manifest", str(path)))
        self.assertEqual([row["name"] for row in self.plan],
                         [name.replace("@swarm-ax/", "@fixture/") for name in NAMES])
        self.assertEqual(self.writes, [])

    def test_denied_environment_continues(self):
        self.set_registry(dict.fromkeys(NAMES, [TRUST]), deny_environment=True)
        result = self.bootstrap("--apply")
        self.assertEqual(result.returncode, 1)
        self.assertIn("need: gh api repos/swarm-ax/agent-orchestration/environments/npm-release "
                      "--method PUT", result.stdout)
