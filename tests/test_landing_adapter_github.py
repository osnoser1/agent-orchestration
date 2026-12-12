"""Landing through the GitHub forge adapter."""

import json
import os
import sys
import unittest

from pathlib import Path

from tests._isolation import isolate_module
from tests._landing_adapter_fixture import LandingAdapterFixture

setUpModule = isolate_module


class LandingAdapter(LandingAdapterFixture, unittest.TestCase):
    def github_gate(self, *options, rc=0):
        return self.gate("--adapter", "github", *options, rc=rc)

    def install_github_double(self):
        gh = self.root / "gh"
        gh.write_text(f"#!{sys.executable}\n" + """
import json
from pathlib import Path
import sys
from urllib.parse import quote

args = sys.argv[1:]
rollup = ["pr", "view", "7", "--repo", "forge.example/team/example",
          "--json", "headRefOid,statusCheckRollup"]
if args != rollup:
    assert args[:3] == ["api", "--hostname", "forge.example"]
    args = args[3:]
with Path("github-calls.jsonl").open("a") as calls:
    calls.write(json.dumps(args) + "\\n")
path = Path("forge.json")
state = json.loads(path.read_text())
if args == rollup:
    response = state["rollup"]
    if response == "fail":
        sys.exit(1)
    print(json.dumps(response))
elif args == ["repos/team/example/pulls/7"]:
    print(json.dumps(dict(number=7, state="open", draft=False,
                          base=dict(repo=dict(full_name="team/example"), sha=state["pr_base"], ref=state["base_ref"]),
                          head=dict(repo=dict(full_name="fork/example"), sha=state["head"]))))
elif args == ["repos/team/example/git/ref/" + quote("heads/" + state["base_ref"], safe="/")]:
    print(json.dumps(dict(ref=state.get("returned_ref") or "refs/heads/" + state["base_ref"],
                          object=dict(type="commit", sha=state["base"]))))
    if changes := state.get("changes_after_ref_read"):
        if len(changes) == 1:
            state.update(changes[0])
        path.write_text(json.dumps(dict(state, changes_after_ref_read=changes[1:])))
elif args[:4] == ["-X", "PUT", "repos/team/example/pulls/7/merge", "-f"]:
    print(json.dumps(dict(merged=True)))
else:
    raise AssertionError(args)
""")
        gh.chmod(0o700)
        self.env["PATH"] = str(self.root) + os.pathsep + self.env["PATH"]
        self.set_forge(pr_base=self.base)
        self.github_calls = self.root / "github-calls.jsonl"

    def check_evidence(self, enabled):
        Path(self.env["AGENT_ORCHESTRATION_ASSETS"]).write_text(
            "preferences: {landing: {github_check_evidence: " + json.dumps(enabled) + "}}\n")

    def rollup_calls(self):
        return sum(json.loads(line)[:2] == ["pr", "view"]
                   for line in self.github_calls.read_text().splitlines())

    def test_check_evidence_disabled_by_default(self):
        self.install_github_double()
        options = ("--write-receipt", str(self.receipt))
        default = self.github_gate(*options)
        receipt = self.receipt.read_bytes()
        self.check_evidence(False)
        self.assertEqual(self.github_gate(*options), default)
        self.assertEqual(self.receipt.read_bytes(), receipt)
        self.assertEqual(self.rollup_calls(), 0)

    def test_opted_in_rollup_uses_exact_head_once_and_keeps_failed_duplicates(self):
        self.install_github_double()
        options = ("--write-receipt", str(self.receipt))
        default = self.github_gate(*options)
        receipt = self.receipt.read_bytes()
        self.check_evidence(True)
        self.set_forge(pr_base=self.base, rollup={"headRefOid": self.head, "statusCheckRollup": [
            {"name": "Unit", "conclusion": "SUCCESS"},
            {"context": "Lint", "state": "SUCCESS"},
            {"name": "Lint", "conclusion": "FAILURE"},
            {"name": "Optional", "conclusion": "SKIPPED"},
            {"name": "In progress", "status": "IN_PROGRESS", "conclusion": ""},
        ]})
        out = self.github_gate(*options)
        summary = f"CI at {self.head}: passed: Unit; failed: Lint; skipped: Optional; pending: In progress"
        advisory = f"advisory: CI failed for Lint at {self.head}"
        self.assertIn(summary, out.splitlines())
        self.assertIn(advisory, out.splitlines())
        self.assertEqual(out.replace(summary + "\n", "").replace(advisory + "\n", ""), default)
        self.assertEqual(self.receipt.read_bytes(), receipt)
        self.assertEqual(self.rollup_calls(), 1)
        self.github_gate("--receipt", str(self.receipt), "--operation", "merge")
        self.assertEqual(self.rollup_calls(), 2)

    def test_clear_followup_replay_reuses_rollup_and_prints_ci_once(self):
        self.install_github_double()
        self.check_evidence(True)
        assets = Path(self.env["AGENT_ORCHESTRATION_ASSETS"])
        with assets.open("a") as stream:
            stream.write("followups: " + json.dumps([
                {"kind": "preferred-review", "ref": "current-task", "needs": "!family-a/T4"},
            ]) + "\n")
        self.set_forge(pr_base=self.base, rollup={"headRefOid": self.head, "statusCheckRollup": []})
        out = self.github_gate("--write-receipt", str(self.receipt), "--clear-followup", "current-task")
        self.assertEqual(self.rollup_calls(), 1)
        self.assertEqual(out.count(f"CI at {self.head}:"), 1)
        self.assertEqual(out.count("action:"), 1)
        self.assertTrue(self.receipt.exists())
        self.assertNotIn("current-task", assets.read_text())

    def test_unavailable_rollup_does_not_change_decision_or_receipt(self):
        self.install_github_double()
        options = ("--write-receipt", str(self.receipt))
        default = self.github_gate(*options)
        receipt = self.receipt.read_bytes()
        self.check_evidence(True)
        cases = [
            ({"headRefOid": self.base, "statusCheckRollup": []}, f"stale head {self.base}"),
            ("fail", "gh exit 1"),
            ({"headRefOid": self.head, "statusCheckRollup": {}}, "invalid gh check response"),
        ]
        for response, reason in cases:
            with self.subTest(reason=reason):
                self.set_forge(pr_base=self.base, rollup=response)
                out = self.github_gate(*options)
                [advisory] = [line for line in out.splitlines() if line.startswith("advisory: GitHub CI")]
                self.assertIn(self.ref, advisory)
                self.assertIn(reason, advisory)
                self.assertEqual(out.replace(advisory + "\n", ""), default)
                self.assertEqual(self.receipt.read_bytes(), receipt)
        self.assertEqual(self.rollup_calls(), len(cases))

    def test_github_direct_merge_reads_the_exact_base_ref_in_the_base_repo(self):
        self.install_github_double()
        branch = "release/week#12+%"
        self.set_forge(base=self.head, base_ref=branch, pr_base=self.base)
        # Both commits exist locally. The review over base..head is stale when the live base already has head.
        self.assertIn("re-review", self.github_gate("--write-receipt", str(self.receipt), rc=3))
        self.assertFalse(self.receipt.exists())
        self.set_forge(base_ref=branch, pr_base=self.head)
        self.github_gate("--write-receipt", str(self.receipt))
        self.assertEqual(json.loads(self.receipt.read_text())["base_tip"], self.target["base"])
        self.github_gate("--receipt", str(self.receipt), "--operation", "merge")
        calls = [json.loads(line) for line in self.github_calls.read_text().splitlines()]
        self.assertIn(["repos/team/example/git/ref/heads/release/week%2312%2B%25"], calls)
        self.assertEqual(calls[-1], ["-X", "PUT", "repos/team/example/pulls/7/merge", "-f",
                                     f"sha={self.head}", "-f", "merge_method=squash"])

    def test_github_rejects_base_or_head_drift_with_an_unchanged_snapshot(self):
        self.install_github_double()
        self.github_gate("--write-receipt", str(self.receipt))
        for changes in (dict(base=self.head), dict(base_ref="another"), dict(head=self.base)):
            with self.subTest(changes=changes):
                self.set_forge(pr_base=self.base, changes_after_ref_read=[{}, changes])
                result = self.github_gate("--receipt", str(self.receipt), "--operation", "merge", rc=3)
                self.assertIn("forge range changed before execution", result)
        self.set_forge(pr_base=self.base, returned_ref="refs/heads/main/suffix")
        self.github_gate("--write-receipt", str(self.receipt), rc=3)
        self.assertNotIn('"PUT"', self.github_calls.read_text())

    def test_github_native_queue_is_refused_before_writes(self):
        self.install_github_double()
        self.github_gate("--write-receipt", str(self.receipt))
        self.check_evidence(True)
        self.assertIn("direct merge only", self.github_gate("--receipt", str(self.receipt), "--operation", "queue", rc=3))
        self.assertNotIn('"PUT"', self.github_calls.read_text())
        self.assertEqual(self.rollup_calls(), 0)

    def test_github_rejects_unverified_configured_signal_at_preflight_and_merge(self):
        self.install_github_double()
        self.github_gate("--write-receipt", str(self.receipt))
        attestation, evidence = self.review_attestation()
        attestation.write_text(json.dumps(evidence))
        options = ("--attestation", str(attestation))
        self.assertIn("trusted executable adapter", self.github_gate("--write-receipt", str(self.receipt), *options, rc=3))
        saved = json.loads(self.receipt.read_text())
        saved.update(base_tip=self.target["base"], head=self.head)
        self.receipt.write_text(json.dumps(saved))
        self.assertIn("trusted executable adapter", self.github_gate("--receipt", str(self.receipt),
                                                                    "--operation", "merge", *options, rc=3))
        self.assertNotIn('"PUT"', self.github_calls.read_text())
