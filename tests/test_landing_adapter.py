"""Exercise land-check and a forge adapter through the CLI."""

import json
import os
import shlex
from pathlib import Path
import sys
import unittest

from tests._isolation import isolate_module, run_cli
from tests.test_land_receipts import ReceiptFixture, SKILL

setUpModule = isolate_module


class LandingAdapter(ReceiptFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.ref = "forge.example/team/example#7"
        self.git("remote", "add", "origin", "git@forge.example:team/example.git")
        self.target = dict(repo="forge.example/team/example", target=self.ref, base=self.base, base_ref="main", head=self.head)
        self.forge = self.root / "forge.json"
        self.calls = self.root / "calls.jsonl"
        self.receipt = self.root / "receipt.json"
        self.live_attestation = self.root / "live-attestation.json"
        self.adapter = self.root / "adapter"
        self.adapter.write_text(f"#!{sys.executable}\n" + """
import json
from pathlib import Path
import sys

state = Path("forge.json")
target = json.loads(state.read_text())
request = json.load(sys.stdin)
with Path("calls.jsonl").open("a") as calls:
    calls.write(json.dumps(request) + "\\n")
assert request.pop("target") == target["target"]
operation = request.pop("operation")
supplied = request.pop("attestation", None)
live_file = Path("live-attestation.json")
live = json.loads(live_file.read_text()) if live_file.exists() else None
verified = (live is not None and supplied == live and live["head"] == target["head"]
            and live["target"] == target["target"])
if operation == "read":
    next_head = target.pop("next_head", None)
    print(json.dumps(dict(target, attestation=live) if verified else target))
    if next_head:
        state.write_text(json.dumps(dict(target, head=next_head)))
else:
    assert supplied is None or verified
    assert request == dict(repo=target["repo"], expected_base=target["base"],
                           expected_base_ref=target["base_ref"], expected_head=target["head"])
""")
        self.adapter.chmod(0o700)
        self.set_forge()
        policy = self.policy.read_text().split("- Surface:", 1)[0]
        self.set_base_policy(policy)
        self.scope()
        self.review("cross", "pool-b", "engine-b")

    def set_forge(self, **fields):
        self.forge.write_text(json.dumps({**self.target, **fields}))

    def set_base_policy(self, text, path=".agents/orchestration.md", *, mode="100644", tree=None):
        """Build a commit on the base side without changing the candidate or its index."""
        content = self.root / "base-policy.txt"
        content.write_text(text)
        base_env = self.env
        self.env = {**base_env, "GIT_INDEX_FILE": str(self.root / "base-index")}
        try:
            self.git("read-tree", tree or self.base)
            blob = self.git("hash-object", "-w", str(content))
            self.git("update-index", "--add", "--cacheinfo", f"{mode},{blob},{path}")
            tree = self.git("write-tree")
            tip = self.git("commit-tree", tree, "-p", self.base, "-m", "base policy")
        finally:
            self.env = base_env
        self.target["base"] = tip
        state = json.loads(self.forge.read_text())
        self.forge.write_text(json.dumps(dict(state, base=tip)))
        return tip

    def base_policy(self):
        return self.git("show", self.target["base"] + ":.agents/orchestration.md") + "\n"

    def operations(self):
        return [json.loads(line)["operation"] for line in self.calls.read_text().splitlines()]

    def gate(self, *options, rc=0):
        return self.cli("land-check", "--repo", str(self.checkout), "--ref", self.ref, "--risk", "high",
                        "--adapter", str(self.adapter), "--target", self.ref, *options, rc=rc)

    def prepare(self, *options, rc=0):
        return self.gate("--write-receipt", str(self.receipt), *options, rc=rc)

    def execute(self, operation, *options, rc=0):
        return self.gate("--receipt", str(self.receipt), "--operation", operation, *options, rc=rc)

    def rebase(self):
        policy = self.base_policy()
        old_head = self.head
        self.git("checkout", "--quiet", "--detach", self.base)
        (self.checkout / "unrelated").write_text("new base\n")
        self.git("add", "unrelated")
        self.git("commit", "--quiet", "-m", "advance base")
        self.base = self.git("rev-parse", "HEAD")
        self.git("cherry-pick", old_head)
        self.head = self.git("rev-parse", "HEAD")
        self.range = ["--base", self.base, "--head", self.head]
        self.set_forge(head=self.head)
        self.set_base_policy(policy)
        self.scope()

    def test_same_head_queues_and_merges_with_preconditions(self):
        self.prepare()
        decision = json.loads(self.receipt.read_text())
        self.assertEqual((decision["decision"], decision["repo"], decision["ref"], decision["target"],
                          decision["base"], decision["head"], decision["risk"]),
                         ("land", self.target["repo"], self.ref, self.ref, self.base, self.head, "high"))
        self.assertEqual(decision["base_tip"], self.target["base"])
        self.execute("queue")
        self.execute("merge")
        self.assertEqual(self.operations(), ["read", "read", "read", "queue", "read", "read", "merge"])

    def test_other_repo_with_the_same_range_cannot_use_evidence(self):
        other_repo = "forge.example/another-team/example"
        other = f"{other_repo}#7"
        self.set_forge(repo=other_repo, target=other)
        self.assertIn("checkout remote", self.prepare("--target", other, rc=3))
        self.assertFalse(self.receipt.exists())

        self.git("remote", "set-url", "origin", f"https://{other_repo}.git")
        self.assertIn("record scope", self.prepare("--target", other, "--ref", other, rc=3))
        self.assertFalse(self.receipt.exists())

    def test_receipt_cannot_execute_after_checkout_remote_changes(self):
        self.prepare()
        self.git("remote", "set-url", "origin", "https://forge.example/another-team/example.git")
        self.assertIn("checkout remote", self.execute("merge", rc=3))
        self.assertNotIn("merge", self.operations())

    def test_other_pr_with_the_same_range_cannot_use_evidence(self):
        self.set_forge(target="forge.example/team/example#42")
        self.assertIn("same canonical forge item", self.prepare("--target", "forge.example/team/example#42", rc=3))
        self.assertFalse(self.receipt.exists())
        other = "forge.example/team/example#42"
        self.assertIn("record scope", self.prepare("--target", other, "--ref", other, rc=3))
        self.assertFalse(self.receipt.exists())

    def test_documented_process_can_request_a_receipt_without_an_adapter(self):
        args = ("--repo", str(self.checkout), "--ref", self.ref, "--target", self.ref, "--risk", "high",
                "--forge-state", str(self.forge))
        result = self.cli("land-check", *args, "--write-receipt", str(self.receipt))
        self.assertIn("pass the receipt to the repository's landing process", result)
        self.assertEqual(json.loads(self.receipt.read_text())["head"], self.head)
        self.cli("land-check", *args, "--receipt", str(self.receipt), "--operation", "merge", rc=3)
        self.assertFalse(self.calls.exists())

    def write_legacy_policy(self, association=None, *, followup_ref=None, approval=None):
        assets = Path(self.env["AGENT_ORCHESTRATION_ASSETS"])
        preferences = {}
        if association is not None:
            preferences["legacy_item_refs"] = association
        if approval is not None:
            preferences["authorized_exceptions"] = [approval]
        content = "preferences:\n  review: " + json.dumps(preferences) + "\n"
        if followup_ref is not None:
            content += "followups: " + json.dumps([
                {"kind": "preferred-review", "ref": followup_ref, "needs": "!family-a/T4"},
            ]) + "\n"
        assets.write_text(content)
        return assets

    def test_fetch_url_rewrite_and_first_url_are_enforced(self):
        self.prepare()
        self.git("config", "url.https://forge.example/another-team/.insteadOf", "git@forge.example:team/")
        self.git("remote", "set-url", "--add", "origin", "https://forge.example/team/example.git")
        self.git("remote", "set-url", "--push", "origin", "https://forge.example/team/example.git")
        self.assertIn("checkout remote", self.execute("merge", rc=3))
        self.cli("review-round", "--repo-dir", str(self.checkout), "--ref", self.ref,
                 "--run-id", "wrong-remote", "--result", "clean", "--evidence", "checks:green", *self.range)
        self.cli("log", "--event", "select", "--repo-dir", str(self.checkout), "--ref", self.ref,
                 "--role", "reviewer", "--complexity", "standard", "--risk", "high",
                 "--provider", "pool-b", "--model", "engine-b", "--effort", "high")
        rows = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        self.assertEqual([row["ref"] for row in rows[-2:]], [self.ref.replace("/", "-")] * 2)
        self.assertNotIn("merge", self.operations())
        self.git("remote", "add", "upstream", "https://forge.example/team/example.git")
        self.execute("merge")

    def test_github_fetch_paths_are_case_insensitive_only_on_github(self):
        self.git("remote", "set-url", "origin", "https://forge.example/TEAM/EXAMPLE.git")
        self.assertIn("checkout remote", self.prepare(rc=3))
        self.git("remote", "set-url", "origin", "git@github.com:TEAM/EXAMPLE.git")
        self.ref = "github.com/team/example#7"
        self.scope()
        self.review("github", "pool-b", "engine-b")
        self.set_forge(repo="github.com/team/example", target=self.ref)
        self.prepare()

    def test_github_ssh_over_443_is_an_effective_fetch_identity(self):
        self.ref = "github.com/team/example#7"
        self.set_forge(repo="github.com/team/example", target=self.ref)
        endpoint = "ssh://git@ssh.github.com:443/TEAM/EXAMPLE.git"
        self.git("config", f"url.{endpoint}.insteadOf", "https://github.com/team/example.git")
        self.git("remote", "set-url", "origin", "https://github.com/team/example.git")
        self.scope()
        self.review("github", "pool-b", "engine-b")
        self.prepare()

        for unrelated in ("ssh://git@ssh.github.com:22/TEAM/EXAMPLE.git",
                          "https://ssh.github.com:443/TEAM/EXAMPLE.git",
                          "ssh://git@ssh.example:443/TEAM/EXAMPLE.git"):
            with self.subTest(url=unrelated):
                self.git("remote", "set-url", "origin", unrelated)
                self.assertIn("checkout remote", self.execute("merge", rc=3))
        self.assertNotIn("merge", self.operations())

    def test_case_variants_cannot_skip_pending_review(self):
        for repo, ref in (("github.com/team/example", "GitHub.com/team/example#7"),
                          ("gitlab.example.com/team/example", "Team/Example#7")):
            with self.subTest(ref=ref):
                self.git("remote", "set-url", "origin", f"https://{repo}.git")
                item = f"{repo}#7"
                self.ref = item
                self.set_forge(repo=repo, target=item)
                self.scope()
                self.review("cross", "pool-b", "engine-b")
                self.write_legacy_policy(followup_ref=ref)
                self.assertIn("associate pending review", self.prepare(rc=3))
                self.write_legacy_policy({item: {"repo": "example", "ref": ref}}, followup_ref=ref)
                self.assertIn("run the cross-family review", self.prepare("--available", "pool-b:engine-b", rc=3))

    def test_gitlink_bumps_match_directory_and_descendant_risk_globs(self):
        self.git("update-index", "--add", "--cacheinfo", f"160000,{self.base},vendor/tool")
        self.git("commit", "-m", "Add gitlink")
        self.base = self.git("rev-parse", "HEAD")
        self.git("update-index", "--cacheinfo", f"160000,{self.base},vendor/tool")
        self.git("commit", "-m", "Bump gitlink")
        self.head = self.git("rev-parse", "HEAD")
        self.range = ["--base", self.base, "--head", self.head]
        self.set_forge(head=self.head)
        self.git("checkout", "--quiet", "--detach", self.base)
        for glob in ("vendor/tool/", "vendor/tool/**", "vendor/*/nested/check.py", "**/restricted/*.py",
                     "other/**", "vendor/else/config.py"):
            with self.subTest(glob=glob):
                self.set_base_policy('- Repo-name: example\n'
                                     '- Review-options: {"cross_family_high_risk": true}\n'
                                     f'- High risk: {glob}\n')
                self.ledger.write_text("")
                self.cli("review-round", "--repo-dir", str(self.checkout), "--ref", self.ref,
                         "--run-id", "unrated", "--result", "clean", "--evidence", "tests:green", *self.range)
                if glob in ("other/**", "vendor/else/config.py"):
                    self.prepare("--risk", "low")
                else:
                    self.assertIn("record scope", self.prepare("--risk", "low", rc=3))

    @unittest.skipIf(os.name != "posix", "requires byte-valued filesystem paths")
    def test_non_utf8_risk_path_holds_landing(self):
        path = os.fsencode(self.checkout) + b"/invalid-\xff"
        with open(path, "wb") as output:
            output.write(b"changed\n")
        self.git("add", ".")
        self.git("commit", "-m", "Add a byte-valued path")
        self.head = self.git("rev-parse", "HEAD")
        self.set_forge(head=self.head)
        self.assertIn("not valid UTF-8", self.prepare("--risk", "low", rc=3))

    def test_installed_adapter_must_be_outside_the_candidate_checkout(self):
        candidate_adapter = self.checkout / "landing-adapter"
        self.adapter.rename(candidate_adapter)
        self.adapter.symlink_to(candidate_adapter)
        self.assertIn("outside the candidate checkout", self.prepare(rc=3))
        self.assertFalse(self.calls.exists())

    def test_completion_and_history_find_historical_attempt_by_both_spellings(self):
        historical = self.ref.replace("/", "-")
        self.cli("log", "--repo-dir", str(self.checkout), "--event", "select", "--ref", historical,
                 "--role", "reviewer", "--complexity", "standard", "--risk", "high",
                 "--provider", "pool-b", "--model", "engine-b", "--effort", "high")
        self.cli("log", "--repo-dir", str(self.checkout), "--event", "complete", "--ref", self.ref,
                 "--role", "reviewer", "--outcome", "ok")
        rows = self.ledger.read_text()
        self.assertNotIn('"select_missing":true', rows)
        self.assertIn("engine-b", self.cli("history", "--ref", historical))
        self.assertIn("engine-b", self.cli("history", "--ref", self.ref))

        legacy = [dict(json.loads(line), ref=historical) for line in rows.splitlines()]
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in legacy))
        self.assertIn("run cross", self.land())
        self.assertIn("record scope", self.prepare(rc=3))

    def test_pr_url_scope_and_association_share_default_ports_and_tabs(self):
        offers = ("--available", "pool-b:engine-b")
        tab = "https://forge.example:443/team/example/pull/7/files#discussion"
        self.write_legacy_policy(followup_ref=tab)
        self.assertIn("associate pending review", self.prepare(*offers, rc=3))
        association = {self.ref: {"repo": "example", "ref": "https://forge.example/team/example/pull/7"}}
        self.write_legacy_policy(association, followup_ref=tab)
        self.assertIn("run the cross-family review", self.prepare(*offers, rc=3))
        for other in ("https://forge.example:8443/team/example/pull/7/checks",
                      "http://forge.example:443/team/example/pull/7",
                      "https://forge.example/team/example/pull/8/commits",
                      "https://forge.example/other/example/pull/7/files"):
            self.write_legacy_policy(followup_ref=other)
            self.prepare(*offers)

    def test_candidate_cannot_disable_the_live_base_signal_or_choose_the_ledger_repo(self):
        self.set_base_policy(self.base_policy() + "- Review-signal: status:independent\n")
        self.policy.write_text("- Repo-name: candidate\n- Review-signal: none\n")
        why = self.prepare("--repo-name", "example", rc=3)
        self.assertIn("configured signal", why)
        self.assertFalse(self.receipt.exists())

        self.set_base_policy("- Repo-name: example\n")
        result = self.prepare("--repo-name", "candidate", rc=3)
        self.assertIn("trusted base repository identity", result)
        self.prepare()
        self.assertEqual(json.loads(self.receipt.read_text())["ledger_repo"], "example")
        self.execute("merge")

    def test_base_policy_precedence_and_cross_family_requirement_ignore_candidate(self):
        fallback = self.set_base_policy("## Orchestration\n- Repo-name: example\n"
                                        '- Review-options: {"cross_family_high_risk": true}\n', "AGENTS.md")
        self.policy.write_text("- Repo-name: example\n"
                               '- Review-options: {"cross_family_high_risk": false}\n')
        rows = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        stripped = [row for row in rows if row["event"] != "review-round"]
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in stripped))
        self.cli("review-round", "--repo-dir", str(self.checkout), "--ref", self.ref, "--run-id", "unrated",
                 "--result", "clean", "--evidence", "tests:green", *self.range)
        self.assertIn("select --role reviewer", self.prepare(rc=3))
        self.assertIn("action: land now", self.land())

        preferred = self.set_base_policy("- Repo-name: example\n", tree=fallback)
        self.prepare()
        self.git("replace", fallback, preferred)
        self.set_forge(base=fallback)
        self.assertIn("select --role reviewer", self.prepare(rc=3))

    def test_unreadable_or_invalid_base_policy_holds(self):
        for policy, mode in (("- Review-signal: invalid\n", "100644"), ("policy.md", "120000")):
            with self.subTest(mode=mode):
                self.set_base_policy(policy, mode=mode)
                self.assertIn("live base policy", self.prepare(rc=3))
        self.set_forge(base="f" * 40)
        self.assertIn("fetch both forge commits", self.prepare(rc=3))
        self.assertFalse(self.receipt.exists())

    def test_qualified_legacy_followups_only_affect_the_referenced_repo_and_item(self):
        offers = ("--available", "pool-b:engine-b")
        for unrelated in ("other/example#7", "team/example#8", "other.example/team/example#7",
                          "forge.example/team/example#8", "PR-8", "#8",
                          "https://github.com/other/example/pull/7", "https://forge.example/team/example/pull/8#discussion"):
            with self.subTest(ref=unrelated):
                self.write_legacy_policy(followup_ref=unrelated)
                self.prepare(*offers)

        for possible in ("team/example#7", "#7", "release-candidate", "https://forge.example/team/example/pull/7"):
            with self.subTest(ref=possible):
                self.write_legacy_policy(followup_ref=possible)
                self.assertIn("associate pending review", self.prepare(*offers, rc=3))

        for ref in ("team/example#7", "release-candidate", "https://forge.example/team/example/pull/7"):
            with self.subTest(associated=ref):
                association = {self.ref: {"repo": "example", "ref": ref}}
                self.write_legacy_policy(association, followup_ref=ref)
                self.assertIn("run the cross-family review", self.prepare(*offers, rc=3))

    def test_null_legacy_associations_fail_check_and_receipt_preflight(self):
        assets = Path(self.env["AGENT_ORCHESTRATION_ASSETS"])
        assets.write_text("preferences:\n  review:\n    legacy_item_refs: null\n")
        self.assertIn("preferences.review.legacy_item_refs", self.cli("check", rc=1))
        self.assertIn("repair preferences.review.legacy_item_refs", self.prepare(rc=3))
        self.assertIn("action: land now", self.land())

    def test_legacy_associations_are_base_only(self):
        assets = Path(self.env["AGENT_ORCHESTRATION_ASSETS"])
        assets.write_text("harnesses:\n  fixture:\n    preferences:\n      review:\n        legacy_item_refs: {}\n")
        self.assertIn("legacy_item_refs in base assets.yaml", self.cli("check", rc=1))
        self.assertIn("legacy_item_refs in base assets.yaml", self.prepare(rc=3))
        self.assertIn("action: land now", self.land())

    def test_pending_legacy_review_is_held_until_associated(self):
        offers = ("--available", "pool-b:engine-b")
        self.write_legacy_policy(followup_ref="PR-7")
        self.assertIn("associate pending review", self.prepare(*offers, rc=3))
        self.set_base_policy("- Repo-name: example\n")
        self.assertIn("associate pending review", self.prepare(*offers, rc=3))

        assets = Path(self.env["AGENT_ORCHESTRATION_ASSETS"])
        assets.write_text(f'preferences:\n  review:\n    legacy_item_refs:\n'
                          f'      "{self.ref}": {{repo: example, ref: PR-7}}\n'
                          'followups: [{kind: preferred-review, ref: PR-7, needs: "!family-a/T4"}]\n')
        before = assets.read_bytes()
        self.assertIn("run the cross-family review", self.prepare(*offers, rc=3))
        self.assertEqual(assets.read_bytes(), before)

        self.git("remote", "add", "other", "https://forge.example/other/example.git")
        self.ref = "forge.example/other/example#7"
        self.set_forge(repo="forge.example/other/example", target=self.ref)
        self.review("other", "pool-b", "engine-b")
        self.prepare(*offers)

    def test_association_records_a_manual_resolution_for_the_same_forge_item(self):
        offers = ("--available", "pool-b:engine-b")
        assets = self.write_legacy_policy(followup_ref="PR-7")
        assets.write_text(assets.read_text().replace("!family-a/T4", "family-a"))
        self.assertIn("associate pending review", self.prepare(*offers, rc=3))
        association = {self.ref: {"repo": "example", "ref": "PR-7"}}
        self.write_legacy_policy(association, followup_ref="PR-7")
        assets.write_text(assets.read_text().replace("!family-a/T4", "family-a"))
        self.prepare(*offers)
        self.assertIn('"reason":"resolved-association"', self.ledger.read_text())

    def test_owner_exception_uses_only_the_associated_item_and_exact_range(self):
        self.set_base_policy('- Repo-name: example\n'
                             '- Review-options: {"cross_family_high_risk": true, "allow_authorized_exception": true}\n')
        self.ledger.write_text("")
        self.scope()
        association = {self.ref: {"repo": "example", "ref": "PR-7"}}
        approved = dict(repo="example", ref="PR-7", base=self.base, head=self.head,
                        approval="https://example.invalid/approvals/7")
        self.write_legacy_policy(approval=approved)
        self.prepare(rc=3)
        for wrong in (dict(repo="elsewhere"), dict(ref="PR-8"), dict(head=self.base)):
            self.write_legacy_policy(association, approval={**approved, **wrong})
            self.prepare(rc=3)
        self.write_legacy_policy(association, approval=approved)
        self.assertIn("authorized exception", self.prepare())
        self.execute("queue")

        qualified_ref = "team/example#7"
        association[self.ref]["ref"] = qualified_ref
        self.write_legacy_policy(association, approval=dict(approved, ref=qualified_ref))
        self.assertIn("authorized exception", self.prepare())

        self.ref = "forge.example/team/example#8"
        self.set_forge(target=self.ref)
        self.scope()
        self.prepare(rc=3)

        self.git("remote", "add", "other", "https://forge.example/other/example.git")
        self.ref = "forge.example/other/example#7"
        self.set_forge(repo="forge.example/other/example", target=self.ref)
        self.scope()
        self.prepare(rc=3)

    def test_head_changes_after_preflight_or_during_execution(self):
        self.prepare()
        self.set_forge(head=self.base)
        self.assertIn("receipt does not match", self.execute("queue", rc=3))
        self.set_forge(base_ref="release")
        self.assertIn("receipt does not match", self.execute("merge", rc=3))
        self.set_forge(next_head=self.base)
        self.assertIn("forge range changed", self.execute("merge", rc=3))
        self.assertEqual(self.operations(), ["read"] * 5)

    def test_changed_patch_requires_review_and_equivalent_patch_requires_new_receipt(self):
        self.prepare()
        self.rebase()
        self.assertIn("receipt does not match", self.execute("queue", rc=3))
        self.assertIn("equivalent patch", self.prepare())
        self.execute("queue")
        self.git("checkout", "--quiet", "--detach", self.head)
        (self.checkout / "index.txt").write_text("different patch\n")
        self.git("commit", "--quiet", "-am", "change the reviewed patch")
        self.set_forge(base=self.base, head=self.git("rev-parse", "HEAD"))
        self.assertIn("re-review the full range", self.prepare(rc=3))
        self.assertIn("receipt does not match", self.execute("merge", rc=3))
        self.assertNotIn("merge", self.operations())

    def test_invalid_policy_or_evidence_requires_a_fresh_receipt(self):
        self.prepare()
        self.review("new-clean", "pool-b", "engine-b")
        self.assertIn("current policy or evidence", self.execute("merge", rc=3))
        self.prepare()
        self.set_base_policy(self.base_policy().replace(
            '"cross_family_high_risk": true', '"cross_family_high_risk": true, "max_rounds": 4'))
        self.assertIn("receipt does not match the forge range", self.execute("queue", rc=3))
        self.assertTrue(set(self.operations()) <= {"read"})

    def test_exception_is_bound_to_its_approval(self):
        rows = self.ledger.read_text().splitlines()
        self.ledger.write_text("".join(line + "\n" for line in rows if json.loads(line)["event"] != "review-round"))
        self.set_base_policy(self.base_policy().replace(
            '"cross_family_high_risk": true', '"cross_family_high_risk": true, "allow_authorized_exception": true'))
        assets = Path(self.env["AGENT_ORCHESTRATION_ASSETS"])
        entry = dict(repo="example", ref=self.ref, base=self.base, head=self.head,
                     approval="https://example.invalid/approvals/7")
        assets.write_text("preferences:\n  review:\n    authorized_exceptions:\n      - " + json.dumps(entry) + "\n")
        self.assertIn("authorized exception", self.prepare())
        self.execute("queue")
        assets.write_text(assets.read_text().replace("/approvals/7", "/approvals/8"))
        self.assertIn("current policy or evidence", self.execute("merge", rc=3))

    def test_hold_and_invalidated_receipt_cannot_execute(self):
        self.prepare()
        approved = json.loads(self.receipt.read_text())
        self.receipt.write_text(json.dumps({**approved, "decision": "hold"}))
        self.execute("queue", rc=3)
        self.receipt.write_text(json.dumps(approved))
        self.assertIn("receipt does not match", self.execute("merge", "--available", "pool-b:engine-b", rc=3))
        self.set_base_policy(self.base_policy() + "- Review-signal: status:independent\n")
        self.assertIn("receipt does not match the forge range", self.execute("merge", rc=3))
        self.assertTrue(set(self.operations()) <= {"read"})

    def review_attestation(self):
        signal = "status:independent"
        self.set_base_policy(self.base_policy() + f"- Review-signal: {signal}\n")
        for role, pool, model in (("implementer", "pool-a", "engine-a"), ("reviewer", "pool-b", "engine-b")):
            effective = f"{pool}:{model}@high"
            self.cli("log", "--event", "select", "--repo-dir", str(self.checkout), "--repo", "example",
                     "--ref", self.ref, "--role", role,
                     "--complexity", "standard", "--risk", "high", "--provider", pool, "--model", model,
                     "--effort", "high", "--requested", effective, "--effective", effective)
        attestation = self.root / "signal.json"
        evidence = dict(signal=signal, run_id="cross", author_run_id="cross", provider="pool-b",
                        model="engine-b", head=self.head, posted_by="reviewer", target=self.ref)
        return attestation, evidence

    def test_external_receipt_requires_live_attestation_from_adapter(self):
        attestation, evidence = self.review_attestation()
        attestation.write_text(json.dumps(evidence))
        self.assertIn("verify the live review attestation",
                      self.prepare("--attestation", str(attestation), rc=3))
        self.assertFalse(self.receipt.exists())

    def test_receipt_requires_the_attestation_for_the_same_forge_item(self):
        attestation, evidence = self.review_attestation()
        options = ("--attestation", str(attestation))
        state = ("--repo", str(self.checkout), "--ref", self.ref, "--target", self.ref, "--risk", "high",
                 "--forge-state", str(self.forge), "--write-receipt", str(self.receipt), *options)
        wrong_item = dict(evidence, target="forge.example/team/example#8")
        attestation.write_text(json.dumps(wrong_item))
        self.assertIn("verify the live review attestation", self.prepare(*options, rc=3))
        self.assertIn("verify the cross-family review attestation", self.cli("land-check", *state, rc=3))

        attestation.write_text(json.dumps(evidence))
        self.cli("land-check", *state)
        self.live_attestation.write_text(json.dumps(evidence))
        self.prepare(*options)
        for invalid in ({key: value for key, value in evidence.items() if key != "target"},
                        wrong_item, dict(evidence, target="forge.example/other/example#7"),
                        dict(evidence, target="team/example#7")):
            with self.subTest(attested_target=invalid.get("target")):
                attestation.write_text(json.dumps(invalid))
                self.assertIn("verify the live review attestation", self.execute("queue", *options, rc=3))
        self.assertNotIn("queue", self.operations())

    def test_equivalent_review_requires_live_evidence_for_queue_and_merge(self):
        attestation, evidence = self.review_attestation()
        attestation.write_text(json.dumps(evidence))
        self.live_attestation.write_text(json.dumps(evidence))
        options = ("--attestation", str(attestation))
        self.prepare(*options)
        self.rebase()
        current = dict(evidence, head=self.head)
        attestation.write_text(json.dumps(current))
        self.assertIn("verify the live review attestation", self.prepare(*options, rc=3))

        self.live_attestation.write_text(json.dumps(current))
        self.assertIn("equivalent patch", self.prepare(*options))
        for operation in ("queue", "merge"):
            self.execute(operation, *options)
        calls = [json.loads(line) for line in self.calls.read_text().splitlines()]
        writes = [call for call in calls if call["operation"] in ("queue", "merge")]
        self.assertEqual([call["attestation"] for call in writes], [current, current])

        self.live_attestation.write_text(json.dumps(dict(current, author_run_id="another-run")))
        for operation in ("queue", "merge"):
            self.assertIn("verify the live review attestation", self.execute(operation, *options, rc=3))
        self.assertEqual([op for op in self.operations() if op != "read"], ["queue", "merge"])

    def test_legacy_owner_repo_ref_keeps_historical_ledger_normalization(self):
        for index, ref in enumerate(("team/example#7", "team.example/example#7", "team.example/sub/example#7")):
            self.ref = ref
            self.scope()
            self.review(f"legacy-{index}", "pool-b", "engine-b")
            self.cli("log", "--event", "select", "--repo-dir", str(self.checkout), "--ref", self.ref,
                     "--role", "reviewer", "--complexity", "standard", "--risk", "high", "--provider", "pool-b",
                     "--model", "engine-b", "--effort", "high")
            rows = [json.loads(line) for line in self.ledger.read_text().splitlines()]
            self.assertEqual([row["ref"] for row in rows[-3:]], [ref.replace("/", "-")] * 3)
            self.assertIn(f"run legacy-{index}", self.land())

    def test_dirty_review_cannot_reuse_a_receipt(self):
        self.prepare()
        (self.checkout / "index.txt").write_text("uncommitted\n")
        self.review("dirty", "pool-b", "engine-b")
        self.assertIn("dirty tree", self.execute("merge", rc=3))
        self.assertNotIn("merge", self.operations())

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

    def test_findings_delta_and_inferred_land_replay(self):
        self.ledger.unlink()  # The replay starts before the first independent review.
        tip = self.target["base"]
        self.git("update-ref", "refs/remotes/origin/main", tip)
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")

        def record(run, *options, rc=0):
            return self.cli("review-round", "--repo-dir", str(self.checkout), "--ref", self.ref,
                            "--run-id", run, "--reviewer", "pool-b:engine-b@high",
                            "--implementer", "engine-a", "--evidence", "checks:green",
                            *self.range, *options, rc=rc)

        previous = self.head
        report = self.root / "review.txt"
        report.write_text("VERDICT: findings\nFINDINGS: regression-vs-base=1\n\nReproduction included below.\n")
        record("findings", "--from-report", str(report))
        (self.checkout / "index.txt").write_text("fixed\n")
        self.git("commit", "-am", "Fix review finding")
        self.head = self.git("rev-parse", "HEAD")
        self.range = ["--base", self.base, "--head", self.head]
        self.scope()
        record("fixed", "--result", "clean", "--delta-from", previous, "--resolves", "findings")
        self.set_forge(head=self.head)
        self.write_legacy_policy(followup_ref="forge.example/team/other#7")

        def land(*options, rc=0):
            return self.cli("land-check", "--repo", str(self.checkout), "--ref", self.ref,
                            "--risk", "high", "--available", "pool-b:engine-b", *options, rc=rc)

        self.assertTrue(land().endswith("action: land now\n"))
        self.prepare("--available", "pool-b:engine-b")
        self.write_legacy_policy(followup_ref="#7")
        self.assertIn("followups --done '#7'", land(rc=3))
        self.write_legacy_policy()
        self.git("commit", "--allow-empty", "-m", "Unreviewed head")
        self.assertIn("record scope", land(rc=3))
        self.git("checkout", "--quiet", "--detach", self.head)
        self.git("symbolic-ref", "--delete", "refs/remotes/origin/HEAD")
        self.assertIn("git remote set-head origin --auto", land(rc=3))

    def test_closed_historical_attempt_is_not_reused_by_completion(self):
        historical = self.ref.replace("/", "-")
        flags = ("--repo-dir", str(self.checkout), "--role", "reviewer")
        self.cli("log", *flags, "--event", "select", "--ref", historical,
                 "--complexity", "standard", "--risk", "high",
                 "--provider", "pool-b", "--model", "engine-b", "--effort", "high")
        self.cli("log", *flags, "--outcome", "ok", "--ref", historical)
        self.cli("log", *flags, "--outcome", "ok", "--ref", self.ref)
        row = json.loads(self.ledger.read_text().splitlines()[-1])
        self.assertEqual(row["ref"], self.ref)
        self.assertTrue(row["select_missing"])

    def test_legacy_host_spellings_hold_with_the_origin_and_clear_command(self):
        for host in ("github.com", "gitlab.example.com"):
            self.ref = f"{host}/team/example#7"
            self.git("remote", "set-url", "origin", f"https://{host}/team/example.git")
            self.set_forge(repo=f"{host}/team/example", target=self.ref)
            self.scope()
            self.review(f"review-{host}", "pool-b", "engine-b")
            for ref in (f"{host}:443/team/example#7", f"{host}/team/example.git#7"):
                with self.subTest(ref=ref):
                    assets = self.write_legacy_policy(followup_ref=ref)
                    data = json.loads(assets.read_text().split("followups: ", 1)[1])
                    data[0].update(thread="review-7", recorded_at="2026-12-04T10:00:00Z")
                    assets.write_text("followups: " + json.dumps(data) + "\n")
                    result = self.prepare(rc=3)
                    self.assertIn(f"followups --done '{ref}'", result)
                    self.assertIn("thread review-7", result)
                    self.assertIn("recorded at 2026-12-04T10:00:00Z", result)

    def test_delta_requires_prior_evidence_and_explicit_resolution(self):
        previous = self.head
        self.ledger.unlink()
        (self.checkout / "index.txt").write_text("fixed\n")
        self.git("commit", "-am", "Fix findings")
        self.head = self.git("rev-parse", "HEAD")
        self.range = ["--base", self.base, "--head", self.head]
        self.scope()
        evidence = ("--repo-dir", str(self.checkout), "--ref", self.ref,
                    "--reviewer", "pool-b:engine-b@high", "--implementer", "engine-a", "--evidence", "tests:green")
        delta = (*evidence, *self.range, "--run-id", "clean", "--result", "clean", "--delta-from", previous)
        self.assertIn(f"record the review of {previous} first", self.cli("review-round", *delta, rc=1))
        self.cli("review-round", *evidence, "--base", self.base, "--head", previous,
                 "--run-id", "findings", "--finding-class", "security")
        self.cli("review-round", *delta)
        self.assertIn("--resolves findings", self.land(rc=3))
        self.cli("review-round", *delta, "--resolves", "findings")
        self.assertIn("run clean", self.land())

    def test_board_joins_forge_ref_selections_with_normalized_threads(self):
        self.cli("log", "--repo-dir", str(self.checkout), "--event", "select", "--ref", self.ref,
                 "--role", "orchestrator", "--complexity", "standard",
                 "--risk", "high", "--provider", "pool-b", "--model", "engine-b", "--effort", "high",
                 "--surface-rule", "phases")
        plans = self.root / "plans"
        plans.mkdir()
        (plans / "example.threads.json").write_text(json.dumps({
            "repo": "example", "threads": [{"ref": self.ref, "role": "orchestrator",
                                            "state": "running", "id": "thread-7"}],
        }))
        result = run_cli(SKILL / "scripts/orch.py", "board", "--json", "--plans-dir", str(plans),
                         cwd=self.root, env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        board = json.loads(result.stdout)
        self.assertEqual(board["plans"][0]["threads"][0]["surface_rule"], "phases")

    def test_review_help_and_errors_share_finding_classes(self):
        classes = "regression-vs-base, security, data-loss, follow-up, accepted-risk, other"
        help_text = self.cli("review-round", "--help")
        rejected = self.cli("review-round", "--repo-dir", str(self.checkout), "--ref", self.ref,
                            "--run-id", "invalid", "--finding-class", "blocker=3", rc=1)
        for output in (help_text, rejected):
            self.assertIn(classes, " ".join(output.split()))

    def test_report_import_rejects_inconsistent_verdicts(self):
        report = self.root / "review.txt"
        options = ("--repo-dir", str(self.checkout), "--ref", self.ref,
                   "--run-id", "invalid", "--from-report", str(report))
        for contents in ("VERDICT: findings\n", "VERDICT: clean\nFINDINGS: security=1\n"):
            with self.subTest(contents=contents):
                report.write_text(contents)
                self.assertIn("FINDINGS:", self.cli("review-round", *options, rc=1))
        report.write_text("VERDICT: clean\n")
        self.assertIn("use --from-report or --result", self.cli("review-round", *options, "--result", "clean", rc=1))

    def test_unscoped_forge_followups_hold_with_scope_and_origin(self):
        for ref in ("current-task", "fix-login-flow"):
            with self.subTest(ref=ref):
                assets = self.write_legacy_policy(followup_ref=ref)
                assets.write_text("followups: " + json.dumps([{
                    "kind": "preferred-review", "ref": ref, "needs": "!family-a/T4",
                    "thread": "review-7", "recorded_at": "2026-12-04T10:00:00Z",
                }]))
                for result in (self.prepare(rc=3), self.land(rc=3)):
                    self.assertIn(f"followups --done {ref}", result)
                    self.assertIn("thread review-7, recorded at 2026-12-04T10:00:00Z", result)
                self.assertFalse(self.receipt.exists())
        self.write_legacy_policy(followup_ref="current-task")
        self.cli("followups", "--done", "current-task")
        self.prepare()

    def test_short_followup_number_is_ambiguous_for_non_numeric_forge_item(self):
        self.ref = "forge.example/team/example#change-abc"
        self.set_forge(target=self.ref)
        self.scope()
        self.review("new-item", "pool-b", "engine-b")
        self.write_legacy_policy(followup_ref="#7")
        self.assertIn("followups --done '#7'", self.prepare(rc=3))

    def test_delta_chain_resolves_all_predecessors_and_holds_for_late_findings(self):
        evidence = ("--repo-dir", str(self.checkout), "--ref", self.ref, "--base", self.base,
                    "--reviewer", "pool-b:engine-b@high", "--implementer", "engine-a", "--evidence", "tests:green")

        def record(run, head, *options):
            return self.cli("review-round", *evidence, "--run-id", run, "--head", head, *options)

        def fix(text):
            (self.checkout / "index.txt").write_text(text)
            self.git("commit", "-am", text)
            return self.git("rev-parse", "HEAD")

        first = self.head
        record("first", first, "--finding-class", "regression-vs-base")
        second = fix("first fix")
        record("second", second, "--delta-from", first, "--finding-class", "security")
        self.head = fix("second fix")
        self.range = ["--base", self.base, "--head", self.head]
        self.scope()
        self.set_forge(head=self.head)
        clean = ("--result", "clean", "--delta-from", second)
        record("incomplete", self.head, *clean, "--resolves", "second")
        self.assertIn("--resolves first", self.prepare(rc=3))
        both = (*clean, "--resolves", "second", "--resolves", "first")
        record("resolved", self.head, *both)
        self.prepare()
        record("late", first, "--finding-class", "security")
        held = self.prepare(rc=3)
        self.assertIn("--resolves late", self.land(rc=3))
        flags = shlex.split(held.split("record a clean round with ")[-1])
        self.assertEqual(set(flags[1::2]), {"first", "second", "late"})
        record("all-resolved", self.head, *clean, *flags)
        self.prepare()

    def test_stale_fetched_tip_suggests_fetch_and_historical_labels_still_work(self):
        self.git("update-ref", "refs/remotes/origin/main", self.base)
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        historical = self.ref.replace("/", "-")
        rows = [dict(json.loads(line), ref=historical) for line in self.ledger.read_text().splitlines()]
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rows))
        self.assertIn("action: land now", self.land())
        self.assertIn("action: land now", self.cli("land-check", "--repo", str(self.checkout),
                                                  "--ref", self.ref, "--risk", "high"))
        previous = self.head
        self.git("commit", "--allow-empty", "-m", "Advance beyond recorded base")
        self.base = previous
        self.head = self.git("rev-parse", "HEAD")
        self.range = ["--base", self.base, "--head", self.head]
        self.review("newer-base", "pool-b", "engine-b")
        result = self.cli("land-check", "--repo", str(self.checkout), "--ref", self.ref, "--risk", "high", rc=3)
        self.assertIn("git fetch origin", result)

    def test_report_regression_without_counts_and_self_are_handled(self):
        report = self.root / "regression.txt"
        report.write_text("VERDICT: regression\n")
        flags = ("--ref", self.ref, "--run-id", "report", "--from-report", str(report))
        self.assertIn("--from-report", self.cli("review-round", *flags, "--self", rc=1))
        self.cli("review-round", "--repo-dir", str(self.checkout), *flags)
        rows = map(json.loads, reversed(self.ledger.read_text().splitlines()))
        latest_round = next(row for row in rows if row.get("event") == "review-round")
        self.assertEqual(latest_round["result"], "regression")

    def test_second_unscoped_followup_offers_rekey_instead_of_another_association(self):
        self.write_legacy_policy({self.ref: {"repo": "example", "ref": "PR-7"}}, followup_ref="release-candidate")
        hold = self.prepare(rc=3)
        self.assertNotIn("preferences.review.legacy_item_refs", hold)
        self.assertIn(f"followups --rekey release-candidate --ref '{self.ref}'", hold)

    def test_landing_hold_prints_one_command_to_clear_and_complete_preflight(self):
        assets = self.write_legacy_policy(followup_ref="current-task")
        flags = ("--repo", str(self.checkout), "--ref", self.ref, "--risk", "high", "--adapter",
                 str(self.adapter), "--target", self.ref, "--write-receipt", str(self.receipt))
        hold = self.cli("land-check", *flags, rc=3)
        command = next(line.removeprefix("if stale, clear and retry: ") for line in hold.splitlines()
                       if line.startswith("if stale, clear and retry: "))
        self.assertIn("current-task", assets.read_text())
        self.cli("land-check", *flags, "--clear-followup", "other", rc=3)
        self.assertIn("current-task", assets.read_text())
        self.assertFalse(self.receipt.exists())
        retried = self.cli(*shlex.split(command)[1:])
        self.assertEqual(retried.count("review receipt:"), 1)
        self.assertNotIn("current-task", assets.read_text())
        self.assertTrue(self.receipt.exists())
        self.execute("merge", "--clear-followup", "current-task", rc=3)
        self.assertNotIn("merge", self.operations())
        self.write_legacy_policy(followup_ref="current-task")
        held = self.land(rc=3)
        retry = next(line.split(": ", 1)[1] for line in held.splitlines() if line.startswith("if stale, clear and retry: "))
        self.assertIn("action: land now", self.cli(*shlex.split(retry)[1:]))

    def test_rekey_and_done_keep_followup_fields_and_comments(self):
        assets = Path(self.env["AGENT_ORCHESTRATION_ASSETS"])
        assets.write_text(
            "followups: # block note\n  # entry note\n  - kind: preferred-review # kind note\n"
            "    ref: current-task\n    needs: '!family-a/T4'\n    after: 2026-12-04T10:00:00Z # after note\n"
            "# preferences note\npreferences: {}\n"
        )
        self.cli("followups", "--rekey", "current-task", "--ref", self.ref)
        changed = assets.read_text()
        self.assertIn("preferred-review # kind note", changed)
        self.assertIn("2026-12-04T10:00:00Z # after note", changed)
        for text in (self.ref, "preferred-review", "!family-a/T4", "2026-12-04T10:00:00Z"):
            self.assertIn(text, changed)
        self.assertNotIn("current-task", changed)
        self.cli("followups", "--done", self.ref)
        cleared = assets.read_text()
        for note in ("block", "entry", "preferences"):
            self.assertIn(f"# {note} note", cleared)
        for note in ("kind", "after"):
            self.assertNotIn(f"# {note} note", cleared)
        self.assertIn("# preferences note\npreferences:", cleared)
        assets.write_text("followups: [{kind: preferred-review, ref: current-task}] # inline note\n")
        self.cli("followups", "--done", "current-task")
        self.assertIn("# inline note", assets.read_text())
        assets.write_text("followups: [\n  {kind: preferred-review, ref: current-task}\n]\n")
        result = self.cli("followups", "--done", "current-task", rc=1)
        self.assertIn("multi-line flow list", result)

    def test_delta_does_not_require_resolving_capped_nonblocking_findings(self):
        self.policy.write_text('- Repo-name: example\n'
                               '- Review-options: {"cross_family_high_risk": true, "max_rounds": 1}\n')
        self.set_base_policy(self.policy.read_text())
        self.ledger.unlink()
        evidence = ("--repo-dir", str(self.checkout), "--ref", self.ref, "--base", self.base,
                    "--reviewer", "pool-b:engine-b@high", "--implementer", "engine-a", "--evidence", "tests:green")
        prior = self.head
        self.cli("review-round", *evidence, "--head", prior, "--run-id", "defer", "--finding-class", "follow-up")
        (self.checkout / "index.txt").write_text("updated\n")
        self.git("commit", "-am", "Update reviewed change")
        self.head = self.git("rev-parse", "HEAD")
        self.range = ["--base", self.base, "--head", self.head]
        self.set_forge(head=self.head)
        self.scope()
        self.cli("review-round", *evidence, "--head", self.head, "--run-id", "clean",
                 "--result", "clean", "--delta-from", prior)
        self.prepare()

    def test_select_prompts_to_scope_new_generic_followup_once(self):
        assets = Path(self.env["AGENT_ORCHESTRATION_ASSETS"])
        pools = self.catalog.with_name("pools.yaml").read_text()
        assets.write_text(pools.rsplit("status: ok", 1)[0] +
                          "status: exhausted\n    exhausted_until: 2026-11-22T10:00:00Z\n")
        args = ("select", "--ui", "--prefer-family", "family-b", "--complexity", "hard", "--risk", "medium",
                "--available", "pool-a:engine-a,pool-b:engine-b", "--now", "2026-11-20T21:00:00Z",
                "--catalog", str(self.catalog))
        for ref in ((), ("--ref", self.ref)):
            with self.subTest(ref=ref):
                result = run_cli(SKILL / "scripts/orch.py", *args, *ref, cwd=self.checkout, env=self.env,
                                 capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(f"] {self.ref if ref else 'current-task'} (needs ", result.stdout)
                self.assertEqual(result.stdout.count("pass --ref ITEM once the item exists"), 0 if ref else 1)

    def test_unscoped_commands_select_one_followup_and_leave_other_item_held(self):
        assets = Path(self.env["AGENT_ORCHESTRATION_ASSETS"])
        assets.write_text("followups: " + json.dumps([
            {"kind": "preferred-review", "ref": "current-task", "needs": "!family-a/T4",
             "thread": f"thread-{tag}", "recorded_at": f"2026-12-04T1{index}:00:00Z"}
            for index, tag in enumerate(("A", "B"))
        ]) + "\n")
        original = assets.read_text()
        hold = self.prepare(rc=3)
        for output in (hold,
                       self.cli("followups", "--done", "current-task", rc=1),
                       self.cli("followups", "--rekey", "current-task", "--ref", self.ref, rc=1),
                       self.prepare("--clear-followup", "current-task", rc=3)):
            self.assertIn("thread thread-A, recorded at 2026-12-04T10:00:00Z", output)
            self.assertIn("thread thread-B, recorded at 2026-12-04T11:00:00Z", output)
        self.assertNotIn("clear and retry:", hold)
        self.assertEqual(assets.read_text(), original)
        self.assertFalse(self.receipt.exists())

        first = next(line for line in hold.splitlines() if line.startswith("followup:") and "thread-A" in line)
        command = shlex.split(first.split("if complete, clear it with ", 1)[1])
        selector = command[command.index("--entry") + 1]
        self.prepare("--clear-followup", "current-task", "--entry", selector, rc=3)
        self.assertNotIn("thread-A", assets.read_text())
        self.assertIn("thread-B", assets.read_text())
        self.assertFalse(self.receipt.exists())
        self.cli(*command[1:], rc=1)

        self.ref = "forge.example/team/example#8"
        self.set_forge(target=self.ref)
        self.scope()
        self.review("other-item", "pool-b", "engine-b")
        later = self.prepare(rc=3)
        self.assertIn("thread-B", later)
        self.assertNotIn("thread-A", later)

        assets.write_text(original)
        rekey = self.cli("followups", "--rekey", "current-task", "--ref", self.ref, rc=1)
        second = next(line for line in rekey.splitlines() if line.startswith("followup:") and "thread-B" in line)
        self.cli(*shlex.split(second.split("; ", 1)[1])[1:])
        remaining = self.prepare(rc=3)
        self.assertIn("thread-A", remaining)
        self.assertNotIn("thread-B", remaining)
        self.assertIn(self.ref, assets.read_text())

    def test_identical_followups_require_distinct_current_selectors(self):
        assets = Path(self.env["AGENT_ORCHESTRATION_ASSETS"])
        row = {"kind": "preferred-review", "ref": "current-task", "needs": "!family-a/T4"}
        assets.write_text("followups: " + json.dumps([row, row]) + "\n")
        choices = self.cli("followups", "--done", "current-task", rc=1)
        commands = [shlex.split(line.split("; ", 1)[1])[1:] for line in choices.splitlines()
                    if line.startswith("followup:")]
        self.assertEqual(len(commands), 2)
        self.assertNotEqual(*commands)
        self.cli(*commands[0])
        self.cli(*commands[0], rc=1)
        self.assertEqual(assets.read_text().count("current-task"), 1)
        self.cli("followups", "--rekey", "current-task", "--ref", "bad ref", rc=1)
        self.assertIn("current-task", assets.read_text())
