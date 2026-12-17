import contextlib
import io
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tools import npm_bootstrap as bootstrap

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


POLICIES = [{"name": "v*", "type": "tag"}, {"name": "main", "type": "branch"}]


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

    def bootstrap(self, *args, npm_command="npm", fake_clock=False, cwd=ROOT, relative_path=False):
        env = {**os.environ, "HOME": str(self.home),
               "PATH": os.path.relpath(self.home, cwd) if relative_path else str(self.home),
               "TMPDIR": str(self.home), "PYTHONPATH": str(ROOT),
               "npm_config_offline": "true", "npm_config_registry": "http://127.0.0.1:9"}
        for key in ("T3CODE_THREAD_ID", "T3CODE_SESSION_ID", "CODEX_THREAD_ID",
                    "AO_NPM_PACKAGES_MANIFEST", "AO_NPM_COMMAND"):
            env.pop(key, None)
        if npm_command is not None:
            env["AO_NPM_COMMAND"] = npm_command
        program = "from tools import npm_bootstrap\nimport sys\n"
        if fake_clock:
            program += """\
now = 0
def advance(seconds):
    global now
    now += seconds
npm_bootstrap.sleep = advance
npm_bootstrap.monotonic = lambda: now
"""
        program += "sys.exit(npm_bootstrap.main(sys.argv[1:]))"
        result = subprocess.run([sys.executable, "-c", program, *args], env=env, cwd=cwd,
                                text=True, capture_output=True, timeout=15)
        calls_path = self.home / "calls.jsonl"
        self.invocations = [json.loads(line) for line in calls_path.read_text().splitlines()] \
            if calls_path.exists() else []
        self.calls = [[arg for arg in (["npm", *cmd[3:]] if cmd[0] == "npx" else cmd)
                       if arg not in ("--no-progress", "--loglevel=notice")
                       and not arg.startswith(("--registry=", "--@"))]
                      for cmd in self.invocations]
        self.writes = [cmd for cmd in self.calls if cmd[:2] == ["npm", "publish"]
                       or cmd[:2] == ["npm", "deprecate"]
                       or cmd[:3] in (["npm", "trust", "github"], ["npm", "trust", "revoke"])
                       or (cmd[0] == "gh" and "--method" in cmd)]
        self.state = json.loads(self.registry.read_text())
        self.plan = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
        return result

    def assert_ok(self, result):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_fresh(self):
        result = self.bootstrap("--apply", npm_command=None)
        self.assert_ok(result)
        self.assertIn("21 writes + 7 trust reads", result.stdout)
        self.assertIn("Up to 28", result.stdout)
        observed = next(line for line in result.stdout.splitlines() if line.startswith("2FA: observed"))
        self.assertIn("about 12 approvals with 2 expiries", observed)
        self.assertIn("5 approvals plus about 5 expired links", observed)
        self.assertIn("2 approvals on a batched resume", observed)
        for phase in ("Phase A", "Wait", "Phase B", "Phase C"):
            self.assertIn(phase, result.stdout)
        self.assertIn("--no-allow-stage-publish", next(c for c in self.calls if c[:3] == ["npm", "trust", "github"]))
        for name in NAMES:
            self.assertIn(f"latest: {name} 0.0.0", result.stdout)
        self.assertTrue(all(cmd[:3] == ["npx", "-y", "npm@latest"]
                            for cmd in self.invocations if cmd[0] != "gh"))
        self.assertTrue(all("--loglevel=notice" in cmd for cmd in self.invocations if cmd[0] != "gh"))
        self.assertEqual(list(self.state["reservations"]), list(NAMES))
        self.assertEqual(self.state["packages"], dict.fromkeys(NAMES, [TRUST]))
        self.assertTrue(self.state["environment"])
        self.assertEqual(self.state["policies"], POLICIES)
        self.assertEqual(self.state["deprecated"], dict.fromkeys(NAMES, "reserved; not yet released"))
        self.assertEqual(len(self.writes), 24)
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
        self.assertEqual(len(self.writes), 14)
        (self.home / "calls.jsonl").unlink()
        self.assert_ok(self.bootstrap("--apply"))
        self.assertEqual(self.writes, [])

    def test_resumes_after_failed_deprecation(self):
        self.set_registry(environment=True, deprecate_fail_once=True, collapse_metadata=True)
        args = self.manifest_for(2)
        first = self.bootstrap("--apply", *args)
        self.assertEqual(first.returncode, 1)
        self.assertIn("npm command failed", first.stdout)
        self.assertEqual(list(self.state["reservations"]), list(NAMES[:2]))
        self.assertEqual(self.state.get("deprecated", {}), {})
        (self.home / "calls.jsonl").unlink()
        self.assert_ok(self.bootstrap(*args))
        self.assertEqual(self.plan[0]["action"], "deprecate-placeholder-and-configure-trust")
        self.assert_ok(self.bootstrap("--apply", *args))
        self.assertEqual(self.writes[0][:3], ["npm", "deprecate", f"{BASE}@0.0.0"])
        self.assertEqual(sum(cmd[:2] == ["npm", "publish"] for cmd in self.writes), 0)
        self.assertEqual(len(self.writes), 4)
        self.assertEqual(self.state["deprecated"], dict.fromkeys(NAMES[:2], "reserved; not yet released"))
        self.assertEqual(self.state["packages"], dict.fromkeys(NAMES[:2], [TRUST]))

    def test_deprecation_readback(self):
        self.set_registry(environment=True, silent_failure=True)
        result = self.bootstrap("--apply", *self.manifest_for(1, timeout=1), fake_clock=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn("could not verify deprecation", result.stdout)
        self.assertEqual(len(self.writes), 3)

    def test_deprecation_visibility_lag(self):
        package = {"name": BASE}
        plan = [(package, True, True, "present", [])]
        retry = ["python3", "tools/npm_bootstrap.py", "--apply"]
        now = [0]

        def sleep(seconds):
            now[0] += seconds

        with patch.object(bootstrap, "deprecate_placeholder") as deprecate, \
                patch.object(bootstrap, "monotonic", side_effect=lambda: now[0]), \
                patch.object(bootstrap, "sleep", side_effect=sleep), \
                patch.object(bootstrap, "view", side_effect=[{}, bootstrap.DEPRECATION]) as view:
            bootstrap.apply_plan(None, plan, {"propagation_timeout_seconds": 24}, retry, None)
        deprecate.assert_called_once_with(None, BASE, retry)
        self.assertEqual([call.args[1:] for call in view.call_args_list], [(f"{BASE}@0.0.0", "deprecated")] * 2)
        self.assertEqual([call.kwargs["timeout"] for call in view.call_args_list], [24, 12])

    def test_unwrapped_metadata(self):
        self.set_registry({BASE: []}, published=self.placeholder_state(1)["published"])
        self.assert_ok(self.bootstrap(*self.manifest_for(1)))
        self.assertEqual(self.plan[0]["action"], "deprecate-placeholder-and-configure-trust")

    def trust_status(self):
        packages, target, registry, _ = bootstrap.load_npm_manifest(MANIFEST)
        npm = bootstrap.NpmCommand([str(self.home / "npm")], registry, packages)
        npm.env["HOME"] = str(self.home)
        with contextlib.redirect_stdout(io.StringIO()):
            return bootstrap.publishers(npm, BASE, target, [])[0]

    def test_dual_permissions(self):
        both = ["createPackage", "createStagedPackage"]
        for challenged in (False, True):
            with self.subTest(challenged=challenged):
                entries = [{**TRUST, "permissions": both}, {**TRUST, "permissions": both[::-1], "id": "other"}]
                self.set_registry({BASE: entries}, trust_2fa=challenged)
                self.assertEqual(self.trust_status(), "present")

    def test_auth_chunks(self):
        url = "https://www.npmjs.com/auth/cli/fixture"
        for message in ("Authenticate your account at:\r\n" + url, url,
                        "Authenticate your account at:\n" + " " * 4100 + url):
            data = (message + "\r\n").encode()
            splits = range(1, len(data)) if len(data) < 4096 else (4096, 4097, data.index(url.encode()) + 1)
            for index in splits:
                with contextlib.redirect_stdout(io.StringIO()) as output:
                    pending = b""
                    for chunk in (data[:index], data[index:index + 1], data[index + 1:]):
                        pending = bootstrap.forward_auth(pending + chunk, False, [])
                self.assertEqual(output.getvalue(), f"need: npm-2fa {url}\n", index)

    def test_propagation(self):
        now = [0]

        def sleep(seconds):
            self.assertGreaterEqual(seconds, 10)
            self.assertLessEqual(seconds, 15)
            now[0] += seconds

        retry = ["python3", "tools/npm_bootstrap.py", "--apply"]
        with patch.object(bootstrap, "monotonic", side_effect=lambda: now[0]), \
                patch.object(bootstrap, "sleep", side_effect=sleep), \
                patch.object(bootstrap, "view", side_effect=[{}, ["0.0.0"], "0.0.1", "0.0.0"]) as view:
            bootstrap.wait_for_placeholders(None, NAMES[:2], 60, retry)
            self.assertEqual([call.args[1:] for call in view.call_args_list],
                             [(name + "@0.0.0", "version") for name in (BASE, NAMES[1], BASE, BASE)])
            self.assertEqual([call.kwargs["timeout"] for call in view.call_args_list], [60, 60, 48, 36])
            self.assertEqual(now[0], 24)
            view.side_effect = None
            view.return_value = None
            with self.assertRaises(bootstrap.Hold) as caught:
                bootstrap.wait_for_placeholders(None, [BASE], 24, retry)
            self.assertEqual(now[0], 48)
            self.assertIn("rerun the same command", caught.exception.reason)
            self.assertEqual(caught.exception.command, retry)
            view.side_effect = subprocess.TimeoutExpired("npm view", 12)
            with self.assertRaises(bootstrap.Hold) as caught:
                bootstrap.wait_for_placeholders(None, [BASE], 12, retry)
            self.assertIn("registry propagation timed out", caught.exception.reason)
            self.assertEqual(caught.exception.command, retry)

    def test_transient_propagation_hold(self):
        retry = ["python3", "tools/npm_bootstrap.py", "--apply", "--skip-trust"]
        transient = bootstrap.Hold("could not read package metadata | npm error code E503",
                                   ["npm", "view"], transient=True)
        with patch.object(bootstrap, "view", side_effect=transient), self.assertRaises(bootstrap.Hold) as caught:
            bootstrap.wait_for_placeholders(None, [BASE], 24, retry)
        self.assertIn("E503", caught.exception.reason)
        self.assertIn("rerun the same command", caught.exception.reason)
        self.assertEqual(caught.exception.command, retry)

    def test_trust_notices_before_web_prompt(self):
        self.set_registry({BASE: [TRUST]}, trust_notices=True, trust_2fa=True)
        result = self.bootstrap(*self.manifest_for(1))
        self.assert_ok(result)
        self.assertIn("need: npm-2fa", result.stdout)
        self.assertEqual(self.plan[0]["trusted_publisher"], "present")

    def test_trust_timeout_redaction(self):
        self.set_registry({BASE: [TRUST]}, trust_2fa=True, trust_timeout=True)
        result = self.bootstrap("--apply", *self.manifest_for(1))
        self.assertEqual(result.returncode, 1)
        failure = result.stdout.split("hold: ")[-1] + result.stderr
        self.assertIn("2FA approval expired", failure)
        self.assertIn("npm error code E404", failure)
        self.assertIn("npm error code EOTP", failure)
        self.assertNotRegex(failure, r"https?://|-/v1/|npm_private|123456")
        self.assertFalse(self.writes)

    def assert_text_mismatch(self, entry, **kwargs):
        self.set_registry({BASE: [entry]}, trust_2fa=True, **kwargs)
        self.assertEqual(self.trust_status(), "mismatch")

    def test_forged_adjacent_fields(self):
        for field, missing, value in (("repository", "environment", "npm-release"),
                                      ("environment", "permissions", "publish"),
                                      ("file", "repository", TRUST["repository"])):
            with self.subTest(field=field):
                entry = dict(TRUST)
                entry[field] += f"\n{missing}: {value}"
                del entry[missing]
                self.assert_text_mismatch(entry)

    def test_text_field_boundaries(self):
        self.assert_text_mismatch(TRUST, trust_reordered=True)
        for field, prefix in (("file", ""), ("repository", "\x1b[0m")):
            entry = dict(TRUST)
            entry[field] += f"\n{prefix}environment: npm-release"
            del entry["environment"]
            self.assert_text_mismatch(entry)

    def test_text_permissions(self):
        self.assert_text_mismatch({key: value for key, value in TRUST.items() if key != "permissions"})
        self.assert_text_mismatch({**TRUST, "permissions": ["createPackage", "unknown"]})
        self.assert_text_mismatch({**TRUST, "permissions": ["createStagedPackage"]})

    def test_duplicate_publish_permissions(self):
        duplicate = {**TRUST, "permissions": ["createPackage", "createPackage"]}
        for challenged in (False, True):
            with self.subTest(challenged=challenged):
                self.set_registry({BASE: [duplicate]}, trust_2fa=challenged)
                self.assertEqual(self.trust_status(), "mismatch")

    def test_injected_trust(self):
        for text_only in (False, True):
            entry = {**TRUST, "file": "npm-publish.yml\n\x1b[0menvironment: npm-release"}
            del entry["environment"]
            self.set_registry({BASE: [entry]}, text_only=text_only)
            self.assertEqual(self.bootstrap("--apply", "--renew-trust", *self.manifest_for(1)).returncode, 1)
            self.assertEqual(self.plan[0]["action"], "hold")
            self.assertFalse(self.writes)

    def test_consecutive_publishers(self):
        self.set_registry({BASE: [TRUST, {**TRUST, "id": "second", "repository": "other/repo"}]})
        result = self.bootstrap("--apply", "--renew-trust", *self.manifest_for(1))
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.plan[0]["action"], "hold")
        self.assertIn("--json", self.calls[-1])
        self.assertFalse(self.writes)

    def test_slow_trust_list_disables_progress(self):
        self.set_registry({BASE: [TRUST]}, trust_spinner=True)
        self.assert_ok(self.bootstrap())
        self.assertEqual(self.plan[0]["trusted_publisher"], "present")
        self.assertTrue(all("--no-progress" in cmd for cmd in self.invocations if cmd[0] == "npm"))

    def test_trust_list_ignores_terminal_prefix(self):
        self.set_registry({BASE: [TRUST]}, trust_controls=True, trust_2fa=True)
        self.assert_ok(self.bootstrap())
        self.assertEqual(self.plan[0]["trusted_publisher"], "present")

    def test_mismatch(self):
        for key, value in {"environment": "other", "repository": "other/repo",
                           "file": "other.yml", "permissions": ["createStagedPackage"],
                           "type": "gitlab"}.items():
            with self.subTest(key=key):
                (self.home / "calls.jsonl").unlink(missing_ok=True)
                self.set_registry({NAMES[0]: [{**TRUST, key: value}]})
                result = self.bootstrap("--apply", "--renew-trust")
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.writes, [])
                self.assertEqual(self.plan[0]["trusted_publisher"], "mismatch")
                self.assertEqual(self.plan[0]["action"], "hold")
                self.assertIn(f"npm trust list {NAMES[0]}", result.stdout.splitlines()[-1])

    def test_logged_out(self):
        self.set_registry(logged_out=True)
        result = self.bootstrap("--apply")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.calls, [["npm", "whoami", "--json"]])
        self.assertEqual(result.stdout.strip(), "need: npm login --auth-type=web "
                         "--registry=https://registry.npmjs.org/ "
                         "--@swarm-ax:registry=https://registry.npmjs.org/")
        self.assertEqual(list(self.home.glob("orch-npm-*")), [])

    def test_relative_npm_command(self):
        cwd = self.home.parent
        command = os.path.relpath(self.home / "npm", cwd)
        result = self.bootstrap(npm_command=command, cwd=cwd)
        self.assert_ok(result)
        self.assertEqual(self.calls[0], ["npm", "whoami", "--json"])

    def test_relative_path_entry(self):
        result = self.bootstrap(cwd=self.home.parent, relative_path=True)
        self.assert_ok(result)
        self.assertEqual(self.calls[0], ["npm", "whoami", "--json"])

    def test_invalid_npm_command_stops_before_authentication(self):
        result = self.bootstrap("--apply", npm_command="'unclosed")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.invocations, [])
        self.assertIn("hold: invalid AO_NPM_COMMAND quoting | next: env AO_NPM_COMMAND=",
                      result.stdout)

    def test_approval_timeout(self):
        self.set_registry(environment=True, approval_timeout=True)
        result = self.bootstrap("--apply", *self.manifest_for(1))
        self.assertEqual(result.returncode, 1)
        failure = result.stdout.split("hold: ")[-1] + result.stderr
        self.assertIn("npm error code E404", failure)
        self.assertIn("npm error code EOTP", failure)
        self.assertIn("2FA approval expired; rerun the same command to resume", failure)
        self.assertIn("wait about 4 minutes for registry propagation before rerunning", failure)
        self.assertIn("--apply", failure)
        self.assertNotRegex(failure, r"(?i)https?://|-/v1/|npm_private|bearer|hidden|123456")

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
            {"name": name, "registry": "https://registry.npmjs.org/",
             "latest_is_placeholder": False, "exists_on_npm": i < 2,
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
        self.set_registry(deny_environment=True)
        result = self.bootstrap("--apply", *self.manifest_for(1))
        self.assertEqual(result.returncode, 1)
        self.assertIn("need: gh api repos/swarm-ax/agent-orchestration/environments/npm-release "
                      "--method PUT", result.stdout)
        self.assertEqual(self.state["deprecated"], {BASE: bootstrap.DEPRECATION})
        self.assertEqual(self.state["packages"], {BASE: []})
        self.assertFalse(any(cmd[:3] == ["npm", "trust", "github"] for cmd in self.calls))

    def test_latest_view_forms(self):
        for version in ("0.0.0", ["0.0.0"]):
            with self.subTest(version=version):
                self.set_registry({BASE: [TRUST]}, latest={BASE: version})
                result = self.bootstrap()
                self.assert_ok(result)
                self.assertTrue(self.plan[0]["latest_is_placeholder"])
                self.assertFalse(self.plan[1]["latest_is_placeholder"])

    def test_classic_otp(self):
        self.set_registry(otp=True, environment=True)
        result = self.bootstrap("--apply")
        self.assertEqual(result.returncode, 1)
        self.assertIn("need: npm-2fa otp", result.stdout)
        self.assertIn("interactive terminal", result.stdout)
        self.assertFalse(self.state["reservations"])

    def test_trust_list_web_2fa(self):
        self.set_registry({BASE: [TRUST]}, trust_2fa=True)
        result = self.bootstrap()
        self.assert_ok(result)
        self.assertIn("need: npm-2fa https://www.npmjs.com/auth/otp/test-challenge", result.stdout)
        self.assertEqual(self.plan[0]["trusted_publisher"], "present")

    def test_registry_overrides_npmrc(self):
        (self.home / ".npmrc").write_text("registry=http://127.0.0.1:8/\n"
                                         "@swarm-ax:registry=http://127.0.0.1:9/\n"
                                         "@fixture:registry=http://127.0.0.1:10/\n")
        data = json.loads(MANIFEST.read_text())
        data["registry"] = "http://127.0.0.1:19/"
        data["platforms"][0]["name"] = "@fixture/orch-test"
        path = self.home / "other.json"
        path.write_text(json.dumps(data))
        self.set_registry({BASE: [TRUST], **dict.fromkeys(NAMES[2:], [TRUST])},
                          environment=True, enforced_registry=data["registry"],
                          scopes=["swarm-ax", "fixture"])
        self.assert_ok(self.bootstrap("--apply", "--manifest", str(path)))
        self.assertTrue(all(row["registry"] == data["registry"] for row in self.plan))
        self.assertIn("@fixture/orch-test", self.state["reservations"])

    def test_renew_replaces_only_matching_trust(self):
        self.set_registry({**dict.fromkeys(NAMES, [TRUST]), BASE: [{**TRUST, "id": "expired"}]},
                          environment=True, **self.placeholder_state(37))
        result = self.bootstrap("--apply", "--renew-trust")
        self.assert_ok(result)
        self.assertEqual([cmd[3] for cmd in self.writes if cmd[:3] == ["npm", "trust", "revoke"]],
                         list(NAMES))
        self.assertIn("14 writes + 14 trust reads", result.stdout)
        start = self.calls.index(self.writes[0])
        self.assertEqual(self.calls[start:start + 14], self.writes)
        self.assertIn("expired", self.writes[0])
        self.assertEqual(self.state["packages"][BASE], [TRUST])

    def test_skip_trust(self):
        self.set_registry(dict.fromkeys(NAMES[1:], []))
        result = self.bootstrap("--apply", "--skip-trust")
        self.assert_ok(result)
        self.assertEqual(self.state["policies"], POLICIES)
        self.assertEqual(list(self.state["reservations"]), [BASE])
        self.assertEqual(self.state["packages"], dict.fromkeys(NAMES, []))
        self.assertFalse(any(cmd[:2] == ["npm", "trust"] for cmd in self.calls))

    @staticmethod
    def placeholder_state(age):
        published = datetime.now(timezone.utc) - timedelta(hours=age)
        return {"published": {BASE: published.isoformat()},
                "deprecated": {BASE: "reserved; not yet released"}}

    def manifest_for(self, count, *, timeout=None):
        path = self.home / "subset.json"
        data = json.loads(MANIFEST.read_text())
        data["platforms"] = data["platforms"][:count - 1]
        if timeout is not None:
            data["propagation_timeout_seconds"] = timeout
        path.write_text(json.dumps(data))
        return ["--manifest", str(path)]

    def test_old_placeholder_requires_renewal(self):
        no_provenance = {"version": "0.0.1-reserved.0",
                         "dist.attestations": {"url": "https://example.test/attestations"}}
        for args, proof in [((), {}), ((), no_provenance), (("--apply",), {}),
                            (("--apply", "--skip-trust"), {}), (("--renew-trust",), {})]:
            with self.subTest(proof=proof, args=args):
                placeholder = {"version": "0.0.0", "dist": {"attestations": {
                    "provenance": {"predicateType": "https://slsa.dev/provenance/v1"}}}}
                self.set_registry({BASE: [TRUST]}, oidc={BASE: proof}, versions={BASE: [placeholder]},
                                  **self.placeholder_state(37))
                result = self.bootstrap(*self.manifest_for(1), *args)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(self.plan[0]["action"], "renew-trust")
                self.assertIn(f"action: renew trust (--renew-trust) | packages: {BASE}",
                              result.stdout.splitlines()[-1])
                self.assertEqual(self.writes, [])

    def test_recent_placeholder_does_not_require_renewal(self):
        self.set_registry({BASE: [TRUST]}, **self.placeholder_state(35))
        self.assert_ok(self.bootstrap())
        self.assertEqual(self.plan[0]["action"], "skip")

    def test_provenanced_marker_clears_guard(self):
        self.set_registry({BASE: [TRUST]}, oidc={BASE: {
            "version": "0.0.1-reserved.0",
            "dist.attestations": {"provenance": {"predicateType": "https://slsa.dev/provenance/v1"}},
        }}, **self.placeholder_state(37))
        self.assert_ok(self.bootstrap())
        self.assertEqual(self.plan[0]["action"], "skip")

    def test_renew_preserves_validated(self):
        proof = {"provenance": {"predicateType": "https://slsa.dev/provenance/v1"}}
        marker = {"version": "0.0.1-reserved.0", "dist.attestations": proof}
        release = {"version": "1.2.3", "dist": {"attestations": proof}}
        self.set_registry(dict.fromkeys(NAMES, [TRUST]), environment=True,
                          oidc={NAMES[1]: marker}, versions={BASE: [release, {"version": "1.2.4", "dist": {}}]},
                          **self.placeholder_state(60))
        self.assert_ok(self.bootstrap(*self.manifest_for(1)))
        args = self.manifest_for(3)
        self.assert_ok(self.bootstrap("--apply", "--renew-trust", *args))
        self.assertEqual([row["action"] for row in self.plan], ["skip", "skip", "renew-trust"])
        self.assertEqual([c[3] for c in self.writes], [NAMES[2], NAMES[2]])

    def test_policy_override(self):
        path = self.home / "custom.json"
        data = json.loads(MANIFEST.read_text())
        data["trusted_publisher"].update(branch="trunk", tag_pattern="rel-*")
        path.write_text(json.dumps(data))
        self.set_registry(dict.fromkeys(NAMES, [TRUST]))
        self.assert_ok(self.bootstrap("--apply", "--manifest", str(path)))
        self.assertEqual(self.state["policies"], [{"name": "rel-*", "type": "tag"},
                                                 {"name": "trunk", "type": "branch"}])

    def test_upgrade_environment(self):
        self.set_registry(dict.fromkeys(NAMES, [TRUST]), environment=True, policies=POLICIES[:1])
        self.assert_ok(self.bootstrap("--apply"))
        self.assertEqual(self.state["policies"], POLICIES)
        self.assertEqual(len(self.writes), 1)

    def test_unexpected_rule(self):
        self.set_registry(dict.fromkeys(NAMES, [TRUST]), environment=True,
                          policies=[{"name": "*", "type": "branch"}])
        self.assertIn("hold: GitHub environment", self.bootstrap("--apply").stdout)
        self.assertFalse(self.writes)

    def test_environment_policy_retry(self):
        self.set_registry(dict.fromkeys(NAMES, [TRUST]), deny_policy=True)
        first = self.bootstrap("--apply")
        self.assertEqual(first.returncode, 1)
        self.assertIn("--method POST -f 'name=v*' -f type=tag", first.stdout)
        self.state["deny_policy"] = False
        self.registry.write_text(json.dumps(self.state))
        (self.home / "calls.jsonl").unlink()
        self.assert_ok(self.bootstrap("--apply"))
        self.assertEqual(self.state["policies"], POLICIES)
        self.assertEqual(len(self.writes), 2)
