"""Landing adapter identity and base policy enforcement."""

import json
import os
from pathlib import Path
import shlex
import unittest

from tests._isolation import isolate_module
from tests._landing_adapter_fixture import LandingAdapterFixture

setUpModule = isolate_module


class LandingAdapter(LandingAdapterFixture, unittest.TestCase):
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
        self.assertIn("base-tip Repo-name example", result)
        self.prepare()
        self.assertEqual(json.loads(self.receipt.read_text())["ledger_repo"], "example")
        self.execute("merge")

    def test_review_recording_after_a_candidate_renames_repo_name(self):
        self.assert_identity_review_path("old-name")

    def test_review_recording_after_a_candidate_adds_repo_name(self):
        self.assert_identity_review_path(None)

    def assert_identity_review_path(self, base_name):
        if base_name:
            self.policy.unlink()
            self.base = self.set_base_policy(f"- Repo-name: {base_name}\n")
            self.git("checkout", "--quiet", "--detach", self.base)
            self.git("cherry-pick", self.head)
        self.policy.write_text("- Repo-name: candidate\n")
        self.git("add", ".agents/orchestration.md")
        self.git("commit", "-m", "Change repository identity")
        self.head = self.git("rev-parse", "HEAD")
        tip = self.set_base_policy(f"- Repo-name: {base_name}\n" if base_name else "")
        self.set_forge(head=self.head)
        self.git("update-ref", "refs/remotes/origin/main", tip)
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        review = ("--repo-dir", str(self.checkout), "--ref", self.ref, "--result", "findings",
                  "--finding-class", "security", "--base", self.base, "--head", self.head,
                  "--evidence", "checks:green")

        for mode, expected in (("normal", base_name or "candidate"), ("receipt", base_name or "example")):
            with self.subTest(mode=mode):
                self.ledger.write_text("")
                if mode == "normal":
                    def land(*flags, rc=0):
                        return self.cli("land-check", "--repo", str(self.checkout), "--ref", self.ref,
                                        "--risk", "low", *flags, rc=rc)

                    source = "base-tip Repo-name" if base_name else "checkout Repo-name"
                    refusal = self.cli("review-round", *review, "--run-id", "blocking", "--repo", "wrong-name", rc=3)
                    next_repo = refusal.split("use --repo ", 1)[1].split(";", 1)[0]
                    self.assertEqual(next_repo, expected)
                    if not base_name:
                        self.assertIn("for a receipt whose base has no Repo-name, use --repo example", refusal)
                    options = ["--repo", next_repo]
                else:
                    def land(*flags, rc=0):
                        return self.prepare("--risk", "low", *flags, rc=rc)

                    source = "base-tip Repo-name" if base_name else "forge repository name"
                    hold = land(rc=3)
                    suggested = hold.split("with review-round ", 1)[1].split(";", 1)[0]
                    options = shlex.split(suggested)
                    self.assertEqual(options, ["--repo", expected, "--base-tip", tip])

                mismatch = land("--repo-name", "wrong-name", rc=3)
                self.assertIn(f"{source} {expected}", mismatch)
                self.assertIn("preferences.ledger.repo_aliases", mismatch)

                self.cli("review-round", *review, "--run-id", "blocking", *options)
                self.assertIn("review findings: blocking", land(rc=3))
                self.assertIn("review findings: blocking", land("--repo-name", expected, rc=3))
                self.assertFalse(self.receipt.exists())

                assets = Path(self.env["AGENT_ORCHESTRATION_ASSETS"])
                assets.write_text(f"preferences: {{ledger: {{repo_aliases: {{former-name: {expected}}}}}}}\n")
                for name in ("candidate", "example", "former-name"):
                    self.cli("review-round", *review, "--run-id", "accepted-" + name, "--repo", name)
                self.assertIn("review findings: accepted-former-name", land(rc=3))

    def test_receipt_range_diff_uses_the_base_tip_to_record_findings(self):
        self.ledger.write_text("")
        policy = self.base_policy().replace("Repo-name: example", "Repo-name: trusted-name")
        self.policy.write_text(policy)
        self.set_base_policy(policy)
        self.scope()
        self.review("approved", "pool-b", "engine-b")
        self.rebase()

        (self.checkout / "index.txt").write_text("change the reviewed patch\n")
        self.policy.unlink()
        (self.checkout / "AGENTS.md").write_text("## Orchestration\n- Repo-name: candidate\n")
        self.git("add", ".")
        self.git("commit", "-m", "Change patch and repository identity")
        self.head = self.git("rev-parse", "HEAD")
        self.range = ["--base", self.base, "--head", self.head]
        self.set_forge(head=self.head)
        self.policy.write_text(policy)
        self.scope()
        self.policy.unlink()

        action = self.prepare(rc=3).splitlines()[-1]
        command = shlex.split(action.split("; record with ", 1)[1])
        self.assertEqual(command[:2], ["orch.py", "review-round"])
        self.assertEqual(command[command.index("--repo") + 1], "trusted-name")
        self.assertEqual(command[command.index("--base-tip") + 1], self.target["base"])
        values = {"$REVIEW_RUN_ID": "range-blocker", "$REVIEWER": "pool-b:engine-b@high",
                  "$REVIEW_RESULT": "findings", "$REVIEW_EVIDENCE": "range-diff:reviewed"}
        self.cli(command[1], *(values.get(arg, arg) for arg in command[2:]), "--finding-class", "security")
        self.assertIn("review findings: range-blocker", self.prepare(rc=3))
        self.assertFalse(self.receipt.exists())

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
