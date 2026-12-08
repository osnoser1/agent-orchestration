"""Landing through the GitHub forge adapter."""

import json
import os
import sys
import unittest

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
assert args[:3] == ["api", "--hostname", "forge.example"]
args = args[3:]
with Path("github-calls.jsonl").open("a") as calls:
    calls.write(json.dumps(args) + "\\n")
path = Path("forge.json")
state = json.loads(path.read_text())
if args == ["repos/team/example/pulls/7"]:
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
        self.assertIn("direct merge only", self.github_gate("--receipt", str(self.receipt), "--operation", "queue", rc=3))
        self.assertNotIn('"PUT"', self.github_calls.read_text())
        self.assertNotIn('"graphql"', self.github_calls.read_text())

    def test_github_rejects_unverified_configured_signal_at_preflight_and_merge(self):
        self.install_github_double()
        self.github_gate("--write-receipt", str(self.receipt))
        attestation, evidence = self.review_attestation()
        attestation.write_text(json.dumps(evidence))
        options = ("--attestation", str(attestation))
        self.assertIn("trusted executable adapter", self.github_gate("--write-receipt", str(self.receipt), *options, rc=3))
        saved = json.loads(self.receipt.read_text())
        saved["base_tip"] = self.target["base"]
        self.receipt.write_text(json.dumps(saved))
        self.assertIn("trusted executable adapter", self.github_gate("--receipt", str(self.receipt),
                                                                    "--operation", "merge", *options, rc=3))
        self.assertNotIn('"PUT"', self.github_calls.read_text())
