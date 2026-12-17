import contextlib
import io
import json
import unittest
from unittest.mock import patch

from tests import test_npm_bootstrap
from tests.test_npm_bootstrap import BASE, MANIFEST, ROOT, TRUST
from tools import npm_bootstrap as bootstrap

LISTING = ("gh api 'repos/swarm-ax/agent-orchestration/rulesets?targets=tag&includes_parents=true' "
           "--paginate --slurp")
POLICY_LIST = ("gh api repos/swarm-ax/agent-orchestration/environments/npm-release/"
               "deployment-branch-policies --paginate --slurp")


def tag_ruleset(**fields):
    return {"id": 7, "target": "tag", "source_type": "Repository", "enforcement": "active",
            "conditions": {"ref_name": {"include": ["refs/tags/v*"], "exclude": []}},
            "rules": [{"type": "creation"}], **fields}


class BootstrapHarness(unittest.TestCase):
    """Reuse the fake npm and gh without inheriting BootstrapTests' cases."""
    setUp = test_npm_bootstrap.BootstrapTests.setUp
    set_registry = test_npm_bootstrap.BootstrapTests.set_registry
    bootstrap = test_npm_bootstrap.BootstrapTests.bootstrap
    assert_ok = test_npm_bootstrap.BootstrapTests.assert_ok
    manifest_for = test_npm_bootstrap.BootstrapTests.manifest_for


class SharedEnvironmentTests(BootstrapHarness):
    def trusted(self, policies):
        self.set_registry({BASE: [TRUST]}, environment=True, policies=policies)
        return self.bootstrap("--apply", *self.manifest_for(1))

    def test_extra_tag_policy_kept(self):
        shared = [{"name": "tools-v*", "type": "tag"}, {"name": "main", "type": "branch"},
                  {"name": "tools-v*", "type": "tag"}]
        result = self.trusted(shared)
        self.assert_ok(result)
        self.assertEqual(self.state["policies"], [*shared, {"name": "v*", "type": "tag"}])
        self.assertEqual(len(self.writes), 1)
        lines = result.stdout.splitlines()
        start = lines.index("environment: npm-release restricted to main and tags v*")
        self.assertEqual(lines[start + 1], "environment: npm-release also allows tags tools-v* (kept)")
        self.assertEqual(sum("also allows" in line for line in lines), 1)

    def test_extra_branch_policy_holds(self):
        result = self.trusted([{"name": "tools-v*", "type": "tag"}, {"name": "release", "type": "branch"}])
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout.splitlines()[-1], "hold: GitHub environment must allow only branch main; "
                         f"remove other branch policies | next: {POLICY_LIST}")
        self.assertFalse(self.writes)


class TagRulesetTests(BootstrapHarness):
    def run_apply(self, **state):
        self.set_registry(**state)
        return self.bootstrap("--apply", *self.manifest_for(1))

    def assert_hold(self, result, reason):
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout.splitlines()[-1], f"hold: {reason} | next: {LISTING}")
        self.assertFalse(self.writes)
        self.assertEqual(self.state["reservations"], {})

    def test_missing_ruleset_holds_before_writes(self):
        self.assert_hold(self.run_apply(rulesets=[]), "no active tag ruleset restricts creation of tags v*; an "
                         "administrator must add one at https://github.com/swarm-ax/agent-orchestration/settings/rules")
        self.assertEqual(self.calls[-1][2], LISTING.split()[2].strip("'"))

    def test_denied_listing(self):
        self.assert_hold(self.run_apply(deny_rulesets=True),
                         "an administrator must check tag rulesets for swarm-ax/agent-orchestration")

    def test_organization_ruleset(self):
        self.assert_ok(self.run_apply(rulesets=[tag_ruleset(enforcement="disabled", id=1),
                                                tag_ruleset(source_type="Organization", id=99)]))
        self.assertIn(["gh", "api", "repos/swarm-ax/agent-orchestration/rulesets/99"], self.calls)
        self.assertNotIn(["gh", "api", "repos/swarm-ax/agent-orchestration/rulesets/1"], self.calls)
        self.assertEqual(self.state["deprecated"], {BASE: bootstrap.DEPRECATION})

    def test_dry_run_skips_rulesets(self):
        self.set_registry(rulesets=[])
        self.assert_ok(self.bootstrap(*self.manifest_for(1)))
        self.assertFalse(any("rulesets" in arg for call in self.calls for arg in call))

    def test_ruleset_shapes(self):
        rejected = {"evaluate": tag_ruleset(enforcement="evaluate"), "disabled": tag_ruleset(enforcement="disabled"),
                    "no creation rule": tag_ruleset(rules=[{"type": "deletion"}, {"type": "update"}]),
                    "no rules": tag_ruleset(rules=None), "branch target": tag_ruleset(target="branch"),
                    "narrower include": tag_ruleset(conditions={"ref_name": {"include": ["refs/tags/v1*"]}}),
                    "overlapping exclude": tag_ruleset(conditions={"ref_name": {
                        "include": ["~ALL"], "exclude": ["refs/tags/v2*"]}}),
                    "missing conditions": tag_ruleset(conditions={}),
                    "non-string ref": tag_ruleset(conditions={"ref_name": {"include": [None]}}),
                    "string include": tag_ruleset(conditions={"ref_name": {"include": "~ALL"}})}
        accepted = {"all": ["~ALL"], "exact": ["refs/tags/v*"], "broader": ["refs/tags/*"],
                    "second include": ["refs/tags/other", "refs/tags/v*"]}
        for name, ruleset in rejected.items():
            with self.subTest(name):
                self.assertFalse(bootstrap.protects_tags(ruleset, "v*"))
        for name, include in accepted.items():
            with self.subTest(name):
                conditions = {"ref_name": {"include": include, "exclude": ["refs/tags/x*"]}}
                self.assertTrue(bootstrap.protects_tags(tag_ruleset(conditions=conditions), "v*"))

    def test_coverage_table(self):
        cases = [
            (["~ALL"], [], "v*", True),
            (["refs/tags/v*"], [], "v*", True),
            (["refs/tags/*"], [], "tools-v*", True),
            (["refs/tags/tools-*"], [], "tools-v*", True),
            (["refs/tags/tools-v*"], [], "tools-v*", True),
            (["refs/tags/v1*"], [], "v*", False),
            (["refs/tags/tools-v*"], [], "v*", False),
            (["refs/tags/v"], [], "v*", False),
            (["refs/heads/*"], [], "v*", False),
            (["refs/tags/**"], [], "v*", False),
            (["refs/tags/v?*"], [], "v*", False),
            (["refs/tags/[v]*"], [], "v*", False),
            (["refs/tags/v*x*"], [], "v*", False),
            ([], [], "v*", False),
            (["~ALL"], ["~ALL"], "v*", False),
            (["~ALL"], ["refs/tags/v1.2.3"], "v*", False),
            (["~ALL"], ["refs/tags/v"], "v*", False),
            (["~ALL"], ["refs/tags/v1*"], "v*", False),
            (["~ALL"], ["refs/tags/*"], "v*", False),
            (["~ALL"], ["refs/tags/?1"], "v*", False),
            (["~ALL"], ["refs/tags/{a,b}"], "v*", False),
            (["~ALL"], ["refs/tags/x*"], "v*", True),
            (["~ALL"], ["refs/tags/tools-v1"], "v*", True),
            (["~ALL"], ["refs/tags/tools*"], "v*", True),
            (["~ALL"], ["refs/tags/v*"], "tools-v*", True),
            (["~ALL"], ["refs/heads/v1"], "v*", True),
        ]
        for include, exclude, pattern, expected in cases:
            with self.subTest(include=include, exclude=exclude, pattern=pattern):
                self.assertIs(bootstrap.ref_name_covers(include, exclude, pattern), expected)


class ResumeCommandTests(BootstrapHarness):
    COMMAND = ["orch", "npm", "bootstrap"]

    def custom_manifest(self, **fields):
        path = self.home / "resume.json"
        data = json.loads(MANIFEST.read_text())
        data["platforms"] = []
        data.update({"bootstrap_command": self.COMMAND, **fields})
        path.write_text(json.dumps(data))
        return path

    def test_hold_paths(self):
        cases = [
            ("failed npm write", dict(deprecate_fail_once=True, collapse_metadata=True), {}, "npm command failed"),
            ("expired approval during publish", dict(approval_timeout=True), {},
             "wait about 4 minutes for registry propagation before rerunning"),
            ("classic OTP", dict(otp=True), {}, "interactive terminal"),
            ("registry readback timeout", dict(silent_failure=True), {"propagation_timeout_seconds": 1},
             "could not verify deprecation"),
        ]
        for name, state, fields, reason in cases:
            with self.subTest(name):
                self.set_registry(environment=True, **state)
                path = self.custom_manifest(**fields)
                result = self.bootstrap("--apply", "--manifest", str(path), fake_clock=True)
                self.assertEqual(result.returncode, 1)
                line = result.stdout.splitlines()[-1]
                self.assertRegex(line, f"^hold: .*{reason}")
                self.assertTrue(line.endswith(f" | next: orch npm bootstrap --apply --manifest {path}"), line)
                self.assertNotIn("python3", result.stdout)

    def test_interrupt(self):
        path = self.custom_manifest()
        with patch.object(bootstrap, "npm_authenticated", side_effect=KeyboardInterrupt), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(bootstrap.main(["--manifest", str(path), "--apply"]), 1)
        self.assertEqual(output.getvalue(), "hold: bootstrap interrupted or local I/O failed | "
                         f"next: orch npm bootstrap --manifest {path} --apply\n")

    def test_auth_holds_use_given_retry(self):
        retry = [*self.COMMAND, "--apply"]
        with contextlib.redirect_stdout(io.StringIO()):
            for pending in (b"Authenticate your account at: http://[::1\n", b"Enter OTP:"):
                with self.subTest(pending=pending), self.assertRaises(bootstrap.Hold) as caught:
                    bootstrap.forward_auth(pending, False, retry)
                self.assertEqual(caught.exception.command, retry)

    def test_holds_before_manifest_keep_default(self):
        path = self.custom_manifest(bootstrap_command=[])
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(bootstrap.main(["--apply", "--manifest", str(path)]), 1)
        script = ROOT / "tools/npm_bootstrap.py"
        self.assertEqual(output.getvalue(), "hold: invalid package manifest; correct its path or contents | "
                         f"next: python3 {script} --apply --manifest {path}\n")

    def test_manifest_values(self):
        self.assertNotIn("bootstrap_command", bootstrap.load_npm_manifest(MANIFEST)[1])
        self.assertEqual(bootstrap.load_npm_manifest(self.custom_manifest())[1]["bootstrap_command"], self.COMMAND)
        for value in ([], "orch npm", [""], ["orch", ""], ["orch\nrm"], ["orch\x7f"], [1], ["orch", None],
                      {"orch": "npm"}, None):
            with self.subTest(value=value):
                with self.assertRaises(ValueError) as caught:
                    bootstrap.load_npm_manifest(self.custom_manifest(bootstrap_command=value))
                self.assertEqual(caught.exception.args, ("bootstrap_command",))
