"""Implementation routing and review receipts through the orchestration CLI."""

import json
import os
from unittest import mock
from pathlib import Path
import tempfile
import unittest

from tests._target_fixture import TargetFixture
from tests._isolation import isolate_module, run_cli
from tests.test_behaviour import INPUTS, SKILL, behaviour

from tests._orch_test_support import _Args, orch

setUpModule = isolate_module


class ForgePolicyScope(unittest.TestCase):
    def test_policy_scope_uses_the_core_ledger(self):
        item = orch.ForgeItem("forge.example/team/example", "7")
        legacy_ref = "legacy ref"
        self.assertEqual(item.policy_scope(legacy_ref), "unscoped")
        with mock.patch.object(orch._ledger, "_ledger_ref_key", return_value="same-key") as ref_key:
            self.assertEqual(item.policy_scope(legacy_ref), "possible")
        self.assertEqual(ref_key.call_args_list, [mock.call(legacy_ref), mock.call(item.ref)])


class ReceiptFixture(TargetFixture):
    cli_runner = staticmethod(run_cli)

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.env = behaviour.fixture_env(self.root)
        (self.root / "checkout").mkdir()
        self.checkout = self.root / "checkout"
        self.policy = self.checkout / ".agents/orchestration.md"
        self.policy.parent.mkdir()
        self.policy.write_text(
            '- Repo-name: example\n- High risk: index.txt\n'
            '- Review-options: {"cross_family_high_risk": true}\n'
            '- Surface: {"delegate_high_risk": true}\n'
        )
        self.base, self.head = behaviour.fixture_checkout(self.checkout, self.env)
        behaviour.fixture_target(self.checkout, self.env, self.base)
        self.ledger = self.root / "ledger.jsonl"
        self.catalog = INPUTS / "catalog.yaml"
        self.range = ["--base", self.base, "--head", self.head]
        self.ref = "EX-7"

    def review_limit(self, maximum):
        Path(self.env["AGENT_ORCHESTRATION_ASSETS"]).write_text(
            f"preferences: {{review: {{max_rounds: {maximum}}}}}\n", encoding="utf-8")

    def cli(self, command, *args, rc=0):
        result = self.cli_runner(
            SKILL / "scripts/orch.py", command, *args, "--catalog", str(self.catalog),
            cwd=self.root, env=self.env, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, rc, result.stdout + result.stderr)
        return result.stdout

    def scope(self):
        return self.cli("scope", "--repo", str(self.checkout), "--base", self.base,
                        "--ref", self.ref, "--author", "pool-a:engine-a@high", "--author-role", "orchestrator")

    def review(self, run, provider, model):
        return self.cli("review-round", "--repo-dir", str(self.checkout), "--ref", self.ref,
                        "--run-id", run, "--result", "clean", "--evidence", "checks:green",
                        "--implementer", "engine-a", "--reviewer", f"{provider}:{model}@high", *self.range)

    def land(self, *options, risk="high", rc=0):
        return self.cli("land-check", "--repo", str(self.checkout), "--ref", self.ref,
                        "--risk", risk, *self.range, *options, rc=rc)

    def record(self, run, head, *options, base=None, result="clean", reviewer="pool-b:engine-b@high", rc=0):
        return self.cli("review-round", "--repo-dir", str(self.checkout), "--ref", self.ref,
                        "--run-id", run, "--result", result, "--evidence", "checks:green",
                        "--base", base or self.base, "--head", head, *options,
                        *(("--implementer", "engine-a", "--reviewer", reviewer) if reviewer else ()), rc=rc)

    def advance(self, description):
        (self.checkout / "index.txt").write_text(description + "\n", encoding="utf-8")
        self.git("commit", "-qam", description)
        self.head = self.git("rev-parse", "HEAD")
        self.range = ["--base", self.base, "--head", self.head]
        self.scope()
        return self.head


class LandReceipts(ReceiptFixture, unittest.TestCase):
    def test_delegation_and_confirmation_use_the_declared_role(self):
        args = ["--repo", str(self.checkout), "--base", self.base, "--role", "orchestrator", "--risk", "high"]
        routed = self.cli("scope", *args, "--task", "implementation", "--outcome", "Update the index",
                          "--stop", "Index counts agree")
        self.assertIn("Outcome: Update the index\nStop criterion: Index counts agree", routed)
        self.assertTrue(routed.endswith("action: select --role implementer and dispatch the worker with this brief\n"))
        self.assertTrue(self.cli("scope", *args, "--task", "confirmation").endswith("action: ok\n"))

    def test_same_family_holds_and_cross_family_clears_same_head(self):
        self.assertIn(f"{self.base}..{self.head}", self.scope())
        self.review("same", "pool-c", "engine-z")
        self.assertIn("select --role reviewer", self.land(risk="low", rc=3))
        self.review("cross", "pool-b", "engine-b")
        self.assertIn("review receipt: cross-family", self.land(risk="low"))
        self.assertTrue(self.land().endswith("action: land now\n"))
        self.assertIn("land-check: holds 1, auto-resolved 1, manually cleared 0, open 0",
                      self.cli("history", "--gates"))

    def test_discovery_does_not_require_a_different_family(self):
        self.configure_target("- Repo-name: example\n- High risk: index.txt\n")
        Path(self.env["AGENT_ORCHESTRATION_ASSETS"]).write_text((INPUTS / "receipts.yaml").read_text())
        self.scope()
        self.review("same", "pool-a", "engine-z")
        out = self.land("--available", "pool-a:engine-z,pool-b:engine-b")
        self.assertIn("review receipt: same-family", out)
        self.assertTrue(out.endswith("action: land now\n"))

    def test_explicit_repo_policy_still_requires_cross_family(self):
        self.scope()
        self.review("same", "pool-a", "engine-z")
        self.assertIn("cross-family", self.land("--available", "pool-a:engine-z,pool-b:engine-b", rc=3))

    def test_malformed_or_changed_evidence_cannot_qualify(self):
        self.scope()
        self.review("cross", "pool-b", "engine-b")
        rows = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        for key, value in [("evidence", [{}]), ("head", "0" * 40), ("family", "family-a")]:
            with self.subTest(key=key):
                self.ledger.write_text("".join(json.dumps(row) + "\n" for row in
                                               [*rows[:-1], {**rows[-1], key: value}]))
                self.assertIn("hold landing", self.land(rc=3))

    def test_missing_usage_history_does_not_relax_a_required_review(self):
        self.scope()
        for pools in (["pool-a"], ["pool-a", "pool-c"]):
            with self.subTest(pools=pools):
                Path(self.env["AGENT_ORCHESTRATION_ASSETS"]).write_text(
                    "version: 1\nproviders:\n" + "".join(f"  - id: {pool}\n    family: family-a\n" for pool in pools))
                self.review(f"same-{pools[-1]}", pools[-1], "engine-z")
                self.assertIn("or rerun on quota recovery", self.land(rc=3))

    def test_default_allows_low_risk_same_family_and_reports_receipt(self):
        self.configure_target("- Repo-name: example\n")
        self.scope()
        self.review("same", "pool-a", "engine-z")
        self.assertIn("review receipt: same-family", self.land(risk="low"))

    def test_exception_must_be_enabled_and_bound_to_this_exact_range(self):
        self.configure_target('- Repo-name: example\n'
                               '- Review-options: {"cross_family_high_risk": true, "allow_authorized_exception": true}\n')
        self.scope()
        self.review("same", "pool-c", "engine-z")
        approval = {
            "repo": "example", "ref": self.ref, "base": self.base,
            "head": self.head, "approval": "https://example.invalid/approval/7",
        }
        assets = Path(self.env["AGENT_ORCHESTRATION_ASSETS"])

        def write_approval(entry):
            assets.write_text("version: 1\npreferences:\n  review:\n    authorized_exceptions:\n"
                              f"      - {json.dumps(entry)}\n")

        discovery = ("--available", "pool-a:engine-a,pool-b:engine-b")
        owner_action = "ask the owner to record an authorized exception for this range"
        write_approval(approval)
        self.advance_policy('- Repo-name: example\n- Review-options: {"cross_family_high_risk": true}\n')
        self.assertNotIn(owner_action, self.land(*discovery, rc=3))
        behaviour.fixture_target(self.checkout, self.env, self.base)
        self.assertIn("review receipt: authorized exception https://example.invalid/approval/7", self.land())
        self.assertIn('"reason":"resolved-exception"', self.ledger.read_text())
        write_approval({**approval, "head": self.base})
        self.assertIn(owner_action, self.land(*discovery, rc=3))
        write_approval(approval)
        self.advance_policy(self.policy.read_text() + "- Review-signal: status:example-review\n")
        self.assertIn("verify the cross-family review attestation", self.land(rc=3))

    def test_exception_matches_a_repository_alias(self):
        self.configure_target('- Repo-name: example\n'
                               '- Review-options: {"cross_family_high_risk": true, "allow_authorized_exception": true}\n')
        self.scope()
        self.review("same", "pool-a", "engine-z")
        approval = {
            "repo": "former-name", "ref": self.ref, "base": self.base,
            "head": self.head, "approval": "https://example.invalid/approval/7",
        }
        Path(self.env["AGENT_ORCHESTRATION_ASSETS"]).write_text(
            "version: 1\npreferences:\n  ledger: {repo_aliases: {former-name: example}}\n"
            f"  review:\n    authorized_exceptions:\n      - {json.dumps(approval)}\n"
        )
        self.assertIn("review receipt: authorized exception", self.land())

    def test_blank_ledger_lines_are_ignored_and_invalid_lines_are_located(self):
        self.scope()
        self.review("cross", "pool-b", "engine-b")
        ledger = self.ledger.read_text()
        self.ledger.write_text("\n  \n" + ledger)
        self.assertIn("review receipt: cross-family", self.land())
        archive = self.ledger.with_name("ledger.jsonl.archive-0000000000000001")
        archive.write_text("\n{malformed\n")
        self.assertIn(f"{archive.name} line 2", self.land(rc=3))

    def test_equivalent_patch_can_reuse_review_with_a_current_author_receipt(self):
        self.scope()
        self.review("cross", "pool-b", "engine-b")
        old_head = self.head
        self.git("commit", "--quiet", "--amend", "-m", "new message")
        self.head = self.git("rev-parse", "HEAD")
        self.assertNotEqual(self.head, old_head)
        self.range = ["--base", self.base, "--head", self.head]
        self.assertIn("record scope", self.land(rc=3))
        self.scope()
        result = self.land()
        self.assertIn(f"equivalent patch {self.base}..{old_head}", result)
        self.assertIn(f"head {self.head}", result)

    def test_test_only_delta_inherits_qualifying_coverage(self):
        self.scope()
        self.review("cross", "pool-b", "engine-b")
        prior = self.head
        (self.checkout / "index.test.txt").write_text("counts agree\n")
        self.git("add", "index.test.txt")
        self.git("commit", "--quiet", "-m", "add confirmation test")
        self.head = self.git("rev-parse", "HEAD")
        self.range = ["--base", self.base, "--head", self.head]
        self.scope()
        review = ["--repo-dir", str(self.checkout), "--ref", self.ref,
                  "--result", "clean", "--evidence", "test:passed", "--delta-from", prior,
                  "--implementer", "engine-a", *self.range]
        self.cli("review-round", *review, "--run-id", "same-delta", "--reviewer", "pool-a:engine-z@high")
        self.land(rc=3)
        self.cli("review-round", *review, "--run-id", "cross-delta", "--reviewer", "pool-b:engine-b@high")
        self.assertIn("run cross-delta", self.land())


class AttestedReceipts(ReceiptFixture, unittest.TestCase):
    def test_receipt_evidence_keeps_only_attested_reviews(self):
        signal, ref = "status:independent", "forge.example/team/example#7"
        self.ref = ref
        self.policy.write_text(f"- Repo-name: example\n- Review-signal: {signal}\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "policy")
        self.base = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/remotes/origin/main", self.base)
        (self.checkout / "change.txt").write_text("change\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "change")
        self.head = self.git("rev-parse", "HEAD")
        self.range = ["--base", self.base, "--head", self.head]
        self.git("remote", "set-url", "origin", "git@forge.example:team/example.git")
        for role, pool, model in (("implementer", "pool-a", "engine-a"), ("reviewer", "pool-b", "engine-b")):
            effective = f"{pool}:{model}@high"
            self.cli("log", "--event", "select", "--repo-dir", str(self.checkout), "--repo", "example",
                     "--ref", ref, "--role", role, "--complexity", "standard", "--risk", "high",
                     "--provider", pool, "--model", model, "--effort", "high",
                     "--requested", effective, "--effective", effective)
        self.review("attested", "pool-b", "engine-b")
        self.review("unattested", "pool-b", "engine-b")
        attestation, forge, receipt = (self.root / name for name in ("signal.json", "forge.json", "receipt.json"))
        attestation.write_text(json.dumps(dict(
            signal=signal, run_id="attested", author_run_id="attested", provider="pool-b",
            model="engine-b", head=self.head, posted_by="reviewer", target=ref)))
        forge.write_text(json.dumps(dict(repo="forge.example/team/example", target=ref,
                                         base=self.base, base_ref="main", head=self.head)))
        args = _Args(repo=str(self.checkout), ref=ref, target=ref, risk="low", forge_state=str(forge),
                     attestation=str(attestation), write_receipt=str(receipt), receipt=None, operation=None,
                     adapter=None, merge_method=None, base=None, head=None, now=None, available=None, full=False,
                     repo_name=None, clear_followup=None, entry=None, catalog=str(self.catalog),
                     assets=self.env["AGENT_ORCHESTRATION_ASSETS"], ledger=str(self.ledger))
        with mock.patch.dict(os.environ, self.env), mock.patch.object(orch, "_finish_landing", return_value=0) as finish:
            self.assertEqual(orch.land_check_cmd(args), 0)
        selected = finish.call_args.args[4]["selected"]["reviews"]
        self.assertEqual([row["run_id"] for row in selected], ["attested"])


class DeltaReview(ReceiptFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.review_limit(12)

    def test_inferred_only_rows_do_not_shift_trusted_rounds(self):
        self.configure_target(self.policy.read_text().replace(
            '"cross_family_high_risk": true',
            '"cross_family_high_risk": true, "max_rounds": 5, "block_followups_before_cap": true'))
        self.scope()
        for run in ("b1", "b2"):
            out = self.cli("review-round", "--repo", "checkout", "--ref", self.ref, "--run-id", run, "--result", "findings", rc=3)
            self.assertIn("map checkout to example", out)
        previous = self.head
        self.record("t1", previous)
        current = self.advance("Update the index")
        self.record("t2", current, reviewer="pool-c:engine-z@high")
        self.record("d1", current, "--delta-from", previous)
        self.record("t3", previous, "--finding-class", "follow-up", result="findings")
        for risk in ("low", "medium", "high"):
            with self.subTest(risk=risk):
                self.assertNotIn("action: land now", self.land(risk=risk, rc=3))

    def test_late_nonblocking_predecessor_findings_allow_landing(self):
        previous = self.head
        self.record("original", previous)
        current = self.advance("Update the index")
        self.record("delta", current, "--delta-from", previous)
        self.assertIn("action: land now", self.land())
        self.record("late", previous, "--finding-class", "follow-up", result="findings")
        self.assertIn("action: land now", self.land())

    def test_earlier_nonblocking_predecessor_findings_allow_landing(self):
        previous = self.head
        self.record("original", previous)
        self.record("second", previous)
        finding = self.record("early", previous, "--finding-class", "accepted-risk", result="findings")
        self.assertIn("then run orch.py land-check", finding)
        current = self.advance("Update the index")
        self.record("delta", current, "--delta-from", previous)
        self.assertIn("action: land now", self.land())

    def test_later_full_review_supersedes_predecessor_findings(self):
        previous = self.head
        self.record("original", previous)
        current = self.advance("Update the index")
        self.record("delta", current, "--delta-from", previous)
        self.assertIn("action: land now", self.land())
        self.record("late", previous, "--finding-class", "security", result="findings")
        self.record("full-current", current)
        self.assertIn("action: land now", self.land())
        self.record("later", previous, "--finding-class", "security", result="findings")
        self.assertIn(f"later on {self.base}..{previous}", self.land(rc=3))

    def test_delta_with_findings_links_later_delta_to_earlier_predecessor(self):
        original = self.head
        self.record("original-findings", original, "--finding-class", "security", result="findings")
        middle = self.advance("First update")
        current = self.advance("Second update")
        initial = self.ledger.read_bytes()
        for result in ("findings", "regression", "design-gap"):
            with self.subTest(result=result):
                self.ledger.write_bytes(initial)
                self.record("middle-findings", middle, "--delta-from", original, "--finding-class", "security",
                            result=result)
                self.record("resolved", current, "--delta-from", middle,
                            "--resolves", "original-findings", "--resolves", "middle-findings")
                self.record("full-current", current)
                self.assertIn("action: land now", self.land())
                self.record("late", original, "--finding-class", "security", result="findings")
                self.assertIn(f"review findings: late on {self.base}..{original}", self.land(rc=3))

    def test_new_delta_edge_cannot_clear_a_finding_on_existing_coverage(self):
        original = self.head
        self.record("original", original)
        first = self.advance("First update")
        self.record("first", first, "--delta-from", original)
        second = self.advance("Second update")
        current = self.advance("Third update")
        self.record("direct", current, "--delta-from", original)
        self.record("full-current", current)
        self.record("late", original, "--finding-class", "security", result="findings")
        self.record("indirect-resolution", first, "--delta-from", original, "--resolves", "late")
        self.record("first-findings", first, "--finding-class", "security", result="findings")
        self.record("second-regression", second, "--delta-from", first, "--finding-class", "security",
                    result="regression")
        self.record("current-delta", current, "--delta-from", second,
                    "--resolves", "first-findings", "--resolves", "second-regression")
        self.assertIn(f"review findings: late on {self.base}..{original}", self.land(rc=3))
        self.record("direct-resolution", current, "--delta-from", original, "--resolves", "late")
        self.assertIn("action: land now", self.land())

    def test_follow_ups_at_cap_require_a_disposition(self):
        self.configure_target('- Repo-name: example\n- Review-options: {"round_counting": "review"}\n')
        self.review_limit(6)
        original = self.head
        self.record("original", original)
        self.record("repeat", original)
        current = self.advance("Update the index")
        self.record("delta", current, "--delta-from", original)
        self.record("late", original, "--finding-class", "security", result="findings")
        self.record("full-current", current, "--finding-class", "follow-up", result="findings")
        self.assertIn(f"review findings: late on {self.base}..{original}", self.land(rc=3))
        (self.root / "pools.yaml").write_text("preferences: {review: {max_rounds: 5, round_counting: patch}}\n")
        self.assertIn("review-round --cap", self.land(rc=3))
        self.review_limit(6)
        self.record("later", original, "--finding-class", "security", result="findings")
        self.assertIn("review-round --cap", self.land(rc=3))

    def test_full_follow_up_review_requires_identified_reviewer_to_supersede(self):
        original = self.head
        self.record("original", original)
        current = self.advance("Update the index")
        self.record("delta", current, "--delta-from", original)
        self.record("full-current", current)
        self.record("late", original, "--finding-class", "security", result="findings")
        hold = f"review findings: late on {self.base}..{original}"
        self.assertIn(hold, self.land(rc=3))
        initial = self.ledger.read_bytes()
        for reviewer in (None,):
            with self.subTest(reviewer=reviewer):
                self.ledger.write_bytes(initial)
                self.record("full-follow-up", current, "--finding-class", "follow-up",
                            result="findings", reviewer=reviewer)
                self.assertIn(hold, self.land(rc=3))

    def test_follow_ups_can_hold_through_inheritance_before_the_cap(self):
        self.configure_target('- Repo-name: example\n- Review-options: {"max_rounds": 10, "block_followups_before_cap": true}\n')
        original = self.head
        self.record("original", original)
        current = self.advance("Update the index")
        self.record("delta", current, "--delta-from", original)
        self.record("full-current", current)
        self.record("late-follow-up", original, "--finding-class", "follow-up", result="findings")
        self.assertIn(f"review findings: late-follow-up on {self.base}..{original}", self.land(risk="low", rc=3))

    def test_corrupted_range_key_refuses_landing(self):
        self.configure_target("- Repo-name: example\n")
        original = self.head
        self.record("original", original)
        current = self.advance("Update the index")
        self.record("delta", current, "--delta-from", original)
        rows = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        review = next(row for row in rows if row.get("run_id") == "original")
        for key in ("base", "head", "delta_from"):
            with self.subTest(key=key):
                self.ledger.write_text("".join(json.dumps({**row, key: [original]} if row is review else row) + "\n"
                                               for row in rows))
                self.assertIn(f"repair the malformed review round original; {key} must be a commit SHA",
                              self.land(risk="low", rc=3))

    def test_invalid_delta_does_not_block_a_later_full_review(self):
        previous = self.head
        self.record("f1", previous, "--finding-class", "security", result="findings")
        current = self.advance("Update the index")
        self.record("delta", current, "--delta-from", previous)
        self.assertIn("--resolves f1", self.land(rc=3))
        self.record("full-current", current)
        self.assertIn("action: land now", self.land())
        self.record("later", previous, "--finding-class", "security", result="findings")
        self.assertIn("--resolves later", self.land(rc=3))

    def test_hold_lists_current_and_predecessor_findings(self):
        previous = self.head
        self.record("original", previous)
        current = self.advance("Update the index")
        self.record("delta", current, "--delta-from", previous)
        self.record("f1", previous, "--finding-class", "security", result="findings")
        self.record("f2", current, "--delta-from", previous, "--finding-class", "security", result="findings")
        hold = self.land(rc=3)
        self.assertIn(f"review findings: f1 on {self.base}..{previous}", hold)
        self.assertIn("review findings: f2\n", hold)

    def test_late_delta_resolution_is_honored_after_a_range_diff(self):
        previous = self.head
        self.record("original", previous)
        current = self.advance("Update the index")
        self.record("delta", current, "--delta-from", previous)
        rebased_base, rebased_head = behaviour.fixture_rebase(self.checkout, self.env, self.base, current)
        self.range = ["--base", rebased_base, "--head", rebased_head]
        self.cli("scope", "--repo", str(self.checkout), "--base", rebased_base,
                 "--ref", self.ref, "--author", "pool-a:engine-a@high", "--author-role", "orchestrator")
        self.record("rebased", rebased_head, "--rebase-from", f"{self.base}..{current}",
                    "--delta-from", self.git("rev-parse", "HEAD^"), base=rebased_base)
        self.assertIn("action: land now", self.land())
        self.record("late", previous, "--finding-class", "security", result="findings")
        self.assertIn('--from-report "$REVIEW_REPORT_FILE" --resolves late', self.land(rc=3))
        self.record("fixed", current, "--delta-from", previous, "--resolves", "late")
        self.assertIn("action: land now", self.land())

    def test_open_range_diff_source_finding_does_not_hide_delta_findings(self):
        original = self.head
        self.record("original", original)
        current = self.advance("Update the index")
        self.record("delta", current, "--delta-from", original)
        rebased_base, rebased = behaviour.fixture_rebase(self.checkout, self.env, self.base, current)
        self.range = ["--base", rebased_base, "--head", rebased]
        self.cli("scope", "--repo", str(self.checkout), "--base", rebased_base,
                 "--ref", self.ref, "--author", "pool-a:engine-a@high", "--author-role", "orchestrator")
        self.record("rebase", rebased, "--rebase-from", f"{self.base}..{current}",
                    "--delta-from", self.git("rev-parse", "HEAD^"), base=rebased_base)
        self.record("late-source", current, "--finding-class", "security", result="findings")
        self.record("late-predecessor", original, "--finding-class", "security", result="findings")
        hold = self.land(rc=3)
        self.assertIn(f"review findings: late-source on {self.base}..{current}", hold)
        self.assertIn(f"review findings: late-predecessor on {self.base}..{original}", hold)

    def test_full_review_after_range_diff_supersedes_equivalent_predecessor_findings(self):
        previous = self.head
        self.record("original", previous)
        current = self.advance("Update the index")
        self.record("delta", current, "--delta-from", previous)
        rebased_base, rebased_head = behaviour.fixture_rebase(self.checkout, self.env, self.base, current)
        self.range = ["--base", rebased_base, "--head", rebased_head]
        equivalent_head = self.git("rev-list", "--reverse", f"{rebased_base}..{rebased_head}").splitlines()[0]
        self.cli("scope", "--repo", str(self.checkout), "--base", rebased_base,
                 "--ref", self.ref, "--author", "pool-a:engine-a@high", "--author-role", "orchestrator")
        self.record("rebased", rebased_head, "--rebase-from", f"{self.base}..{current}",
                    "--delta-from", self.git("rev-parse", "HEAD^"), base=rebased_base)
        self.assertIn("action: land now", self.land())
        self.record("late-equivalent", equivalent_head, "--finding-class", "security",
                    base=rebased_base, result="findings")
        self.assertIn(f"late-equivalent on {rebased_base}..{equivalent_head}", self.land(rc=3))
        self.record("full-rebased", rebased_head, base=rebased_base)
        self.assertIn("action: land now", self.land())

    def test_delta_inherits_late_findings_on_a_patch_equivalent_predecessor(self):
        previous = self.head
        self.record("original", previous)
        current = self.advance("Update the index")
        self.record("delta", current, "--delta-from", previous)
        self.assertIn("action: land now", self.land())
        self.git("reset", "--hard", self.base)
        self.git("commit", "--allow-empty", "-qm", "Advance the equivalent base")
        equivalent_base = self.git("rev-parse", "HEAD")
        self.git("cherry-pick", previous)
        equivalent_head = self.git("rev-parse", "HEAD")
        self.git("reset", "--hard", current)
        self.record("late-equivalent", equivalent_head, "--finding-class", "security",
                    base=equivalent_base, result="findings")
        self.assertIn(f"late-equivalent on {equivalent_base}..{equivalent_head}", self.land(rc=3))
        self.record("fixed", previous, "--resolves", "late-equivalent")
        self.assertIn("action: land now", self.land())

    def test_delta_of_delta_inherits_and_resolves_late_findings(self):
        original = self.head
        self.record("original", original)
        middle = self.advance("First update")
        self.record("first-delta", middle, "--delta-from", original)
        current = self.advance("Second update")
        self.record("second-delta", current, "--delta-from", middle)
        self.record("full-current", current)
        self.assertIn("action: land now", self.land())
        self.record("late", original, "--finding-class", "security", result="findings")
        self.assertIn(f"late on {self.base}..{original}", self.land(rc=3))
        self.record("fixed", current, "--delta-from", middle, "--resolves", "late")
        self.assertIn("action: land now", self.land())

    def test_predecessor_walk_terminates_on_long_chain_with_cycle(self):
        from orch_review_ranges import _inherited_review_findings

        heads = [f"{n:040x}" for n in range(1100)]
        rows = [dict(base=self.base, head=head, dirty=False, result="clean", run_id=f"round-{n}",
                     **({"delta_from": heads[n - 1]} if n else {}))
                for n, head in enumerate(heads)]
        rows.insert(2, dict(rows[0], run_id="cycle", delta_from=heads[1]))
        late = dict(rows[0], run_id="late", result="findings", finding_classes={"security": 1})
        bound = list(enumerate([*rows, late], 1))
        options = {"max_rounds": 2, "after_cap_blocking": ["security"], "stop_on_regression": True}
        self.assertEqual(_inherited_review_findings(
            orch, bound, [bound[-2]], {}, lambda examined, target: examined == target, options,
            lambda source, reviewed: True,
        ), [late])


class RebaseReview(ReceiptFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.review_limit(12)

    def rebase(self, *, record_author=True, separate_fix=False):
        base, head = behaviour.fixture_rebase(self.checkout, self.env, self.base, self.head, separate_fix=separate_fix)
        self.range = ["--base", base, "--head", head]
        if record_author:
            self.cli("scope", "--repo", str(self.checkout), "--base", base, "--ref", self.ref,
                     "--author", "pool-b:engine-b@high", "--author-role", "implementer")

    def record(self, *options, rc=0):
        return self.cli("review-round", "--repo-dir", str(self.checkout), "--ref", self.ref,
                        "--run-id", "range-diff", "--result", "clean", "--evidence", "checks:green",
                        "--implementer", "engine-b", "--reviewer", "pool-a:engine-a@high",
                        *self.range, "--rebase-from", self.head, *options, rc=rc)

    def test_hold_command_records_rebase_review_and_allows_landing(self):
        import shlex

        self.scope()
        self.review("approved", "pool-b", "engine-b")
        self.rebase(separate_fix=True)
        action = self.land(rc=3).splitlines()[-1]
        rebased = self.git("rev-parse", f"{self.range[3]}^")
        self.assertIn(f"git range-diff {self.base}..{self.head} {self.range[1]}..{rebased}", action)
        self.assertIn(f"--delta-from {rebased}", action)
        prefix, separator, command = action.partition("; record with ")
        self.assertTrue(separator, prefix)
        command = shlex.split(command)
        self.assertEqual(command[:2], ["orch.py", "review-round"])
        report = self.root / "report.txt"
        report.write_text("VERDICT: clean\n")
        values = {"$REVIEW_RUN_ID": "range-diff", "$REVIEWER": "pool-a:engine-a@high",
                  "$REVIEW_REPORT_FILE": str(report), "$REVIEW_EVIDENCE": "range-diff:reviewed"}
        out = self.cli(command[1], *(values.get(arg, arg) for arg in command[2:]))
        self.assertIn("(range-diff)", out)
        row = json.loads(self.ledger.read_text().splitlines()[-1])
        self.assertEqual(
            {k: row[k] for k in ("scope", "old_base", "old_head", "base", "head")},
            dict(scope="range-diff", old_base=self.base, old_head=self.head, base=self.range[1], head=self.range[3]),
        )
        self.assertIn("action: land now", self.land())

        rows = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        for changed in ([r for r in rows if r.get("run_id") != "approved"],
                        [r for r in rows if not (r["event"] == "implementation" and r["head"] == self.range[3])],
                        [*rows[:-1], {**row, "family": "family-b"}]):
            with self.subTest(changed=changed):
                self.ledger.write_text("".join(json.dumps(r) + "\n" for r in changed))
                self.assertIn("action: hold landing", self.land(risk="low", rc=3))

    def test_prior_findings_must_be_resolved(self):
        self.scope()
        self.cli("review-round", "--repo-dir", str(self.checkout), "--ref", self.ref,
                 "--run-id", "findings", "--result", "findings", "--evidence", "checks:green", *self.range)
        self.review("parallel-clean", "pool-b", "engine-b")
        self.rebase()
        self.assertIn("resolve all findings", self.record(rc=1))
        self.cli("review-round", "--repo-dir", str(self.checkout), "--ref", self.ref,
                 "--run-id", "resolved", "--result", "clean", "--resolves", "findings",
                 "--evidence", "checks:green", "--implementer", "engine-a",
                 "--reviewer", "pool-b:engine-b@high", "--base", self.base, "--head", self.head)
        self.record("--result", "findings")
        self.assertIn("fix the findings and re-review the delta", self.land(rc=3))

    def test_range_diff_requires_valid_scope_and_committed_ranges(self):
        self.scope()
        self.review("approved", "pool-b", "engine-b")
        self.rebase(record_author=False)
        self.assertIn(f"--base {self.range[1]} --head {self.range[3]}", self.record(rc=1))
        self.cli("scope", "--repo", str(self.checkout), "--base", self.range[1], "--ref", self.ref,
                 "--author", "pool-b:engine-b@high", "--author-role", "implementer")
        self.assertIn("pass --implementer engine-b", self.record("--implementer", "engine-z", rc=1))
        self.assertIn("clean tree", self.record("--dirty", rc=1))
        self.assertIn("pass a distinct full old head SHA", self.record("--rebase-from", "", rc=1))
        self.assertIn("is not an ancestor", self.record("--rebase-from", f"{self.head}..{self.base}", rc=1))
        self.record()
        self.record()
        self.assertIn("action: land now", self.land())

    def test_range_diff_cannot_resolve_findings_on_the_new_range(self):
        self.scope()
        self.review("approved", "pool-b", "engine-b")
        self.rebase()
        self.cli("review-round", "--repo-dir", str(self.checkout), "--ref", self.ref,
                 "--run-id", "new-findings", "--result", "findings", "--evidence", "checks:green", *self.range)
        self.assertIn("fix the findings and re-review the delta", self.land(rc=3))
        self.assertIn("--resolves", self.record("--resolves", "new-findings", rc=1))
        self.record()
        self.assertIn("--resolves", self.cli(
            "review-round", "--repo-dir", str(self.checkout), "--ref", self.ref,
            "--run-id", "range-diff", "--resolves", "new-findings", rc=1,
        ))
        self.assertIn("fix the findings and re-review the delta", self.land(rc=3))
        self.change_last_review(resolves=["new-findings"])
        self.assertIn("fix the findings and re-review the delta", self.land(rc=3))

    def change_last_review(self, **changes):
        rows = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        rows[-1].update(changes)
        self.write_ledger(rows)

    def write_ledger(self, rows):
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rows))

    def assert_full_review_hold(self, *options, reason, risk="high"):
        action = self.land(*options, risk=risk, rc=3).splitlines()[-1]
        self.assertIn("re-review the full range", action)
        self.assertIn(reason, action)
        self.assertIn("review-round --repo-dir", action)
        self.assertNotIn(" --rebase-from ", action)

    def test_hold_rejects_missing_old_commits_and_receipts(self):
        self.scope()
        self.review("approved", "pool-b", "engine-b")
        self.rebase()
        rows = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        self.write_ledger(rows[1:])
        self.assert_full_review_hold(reason="previously reviewed range")
        missing = "1" * 40
        self.write_ledger([rows[0], {**rows[1], "head": missing}, rows[2]])
        self.assert_full_review_hold(reason="all four range-diff commits")

    def test_hold_rejects_unresolved_findings_in_a_rebase_chain(self):
        self.scope()
        self.review("approved", "pool-b", "engine-b")
        self.rebase()
        self.record("--result", "findings")
        base, head = behaviour.fixture_rebase(self.checkout, self.env, self.range[1], self.range[3], suffix="-again")
        self.range = ["--base", base, "--head", head]
        self.cli("scope", "--repo", str(self.checkout), "--base", base, "--ref", self.ref,
                 "--author", "pool-b:engine-b@high", "--author-role", "implementer")
        self.assert_full_review_hold(reason="resolve all findings")

    def test_unrelated_range_cannot_reuse_an_earlier_review(self):
        self.scope()
        self.review("approved", "pool-b", "engine-b")
        self.rebase()
        base = self.range[1]
        self.git("reset", "--hard", base)
        (self.checkout / "unrelated.txt").write_text("independent patch\n")
        self.git("add", "unrelated.txt")
        self.git("commit", "--quiet", "-m", "unrelated feature")
        self.range = ["--base", base, "--head", self.git("rev-parse", "HEAD")]
        self.cli("scope", "--repo", str(self.checkout), "--base", base, "--ref", self.ref,
                 "--author", "pool-b:engine-b@high", "--author-role", "implementer")
        self.assert_full_review_hold(reason="pairs no commits")
        self.assertIn("pairs no commits", self.record(rc=1))

        # Recreate the original patch on an orphan base so Git can pair it but the histories do not meet.
        tree = self.git("rev-parse", f"{self.base}^{{tree}}")
        base = self.git("commit-tree", tree, "-m", "orphan base")
        self.git("update-ref", "refs/remotes/origin/main", base)
        self.git("reset", "--hard", base)
        self.git("cherry-pick", self.head)
        (self.checkout / "index.txt").write_text("orphan follow-up\n")
        self.git("commit", "--quiet", "-am", "orphan follow-up")
        self.range = ["--base", base, "--head", self.git("rev-parse", "HEAD")]
        self.cli("scope", "--repo", str(self.checkout), "--base", base, "--ref", self.ref,
                 "--author", "pool-b:engine-b@high", "--author-role", "implementer")
        self.assert_full_review_hold(reason="shared base history")
        self.assertIn("shared base history", self.record(rc=1))

    def test_invalid_range_diff_does_not_shadow_valid_full_review(self):
        self.scope()
        self.review("approved", "pool-b", "engine-b")
        self.rebase()
        self.cli("review-round", "--repo-dir", str(self.checkout), "--ref", self.ref,
                 "--run-id", "full-new", "--result", "clean", "--evidence", "checks:green",
                 "--implementer", "engine-b", "--reviewer", "pool-a:engine-a@high", *self.range)
        self.record()
        self.change_last_review(old_head="invalid")
        self.assertIn("run full-new", self.land())
        self.assertIn("action: repair the malformed review round in the review ledger", self.record(rc=1))

    def test_missing_catalog_has_its_own_recovery_action(self):
        self.scope()
        self.review("approved", "pool-b", "engine-b")
        self.rebase()
        self.record()
        self.catalog = self.root / "missing-catalog.yaml"
        self.assertIn("pass a readable --catalog", self.land(rc=3))

    def test_invalid_range_diff_findings_hold_despite_clean_full_review(self):
        self.scope()
        self.review("approved", "pool-b", "engine-b")
        self.rebase()
        self.record("--result", "findings")
        self.cli("review-round", "--repo-dir", str(self.checkout), "--ref", self.ref,
                 "--run-id", "full-new", "--result", "clean", "--evidence", "checks:green",
                 "--implementer", "engine-b", "--reviewer", "pool-a:engine-a@high", *self.range)
        rows = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        self.write_ledger([{**row, "old_head": "invalid"} if row.get("scope") == "range-diff" else row
                           for row in rows])
        self.assertIn("repair the malformed review round", self.land(rc=3))

    def test_findings_reported_after_range_diff_hold_until_resolved(self):
        self.scope()
        self.review("approved", "pool-b", "engine-b")
        self.rebase()
        self.record()
        rebased_range = self.range
        self.assertIn("action: land now", self.land())
        base, head = behaviour.fixture_rebase(self.checkout, self.env, rebased_range[1], rebased_range[3],
                                             suffix="-again", separate_fix=False)
        self.range = ["--base", base, "--head", head]
        self.cli("scope", "--repo", str(self.checkout), "--base", base, "--ref", self.ref,
                 "--author", "pool-b:engine-b@high", "--author-role", "implementer")
        self.record("--run-id", "chained", "--rebase-from", rebased_range[3])
        self.assertIn("action: land now", self.land())
        previous = ("--base", self.base, "--head", self.head)
        review = ("--repo-dir", str(self.checkout), "--ref", self.ref, "--evidence", "checks:green",
                  "--implementer", "engine-a", "--reviewer", "pool-b:engine-b@high")
        self.cli("review-round", *review, *previous, "--run-id", "late-findings",
                 "--result", "findings", "--finding-class", "security")
        chained_range = self.range
        for examined in (rebased_range, chained_range):
            self.range = examined
            held = self.land(rc=3)
            self.assertIn(f"late-findings on {self.base}..{self.head}", held)
            self.assertIn("--resolves", held.splitlines()[-1])
        self.cli("review-round", *review, *previous, "--run-id", "verified-resolution",
                 "--result", "clean", "--resolves", "late-findings")
        self.assertIn("action: land now", self.land())

    def test_rebase_keeps_same_base_delta_findings_in_scope(self):
        predecessor = self.head
        review = ("--repo-dir", str(self.checkout), "--ref", self.ref, "--base", self.base,
                  "--evidence", "checks:green", "--implementer", "engine-a", "--reviewer", "pool-b:engine-b@high")
        self.cli("review-round", *review, "--head", predecessor, "--run-id", "earlier-findings",
                 "--result", "findings", "--finding-class", "security")
        (self.checkout / "index.txt").write_text("fix from review\n")
        self.git("commit", "--quiet", "-am", "fix findings")
        self.head = self.git("rev-parse", "HEAD")
        self.range = ["--base", self.base, "--head", self.head]
        self.scope()
        delta = (*review, "--head", self.head, "--result", "clean", "--delta-from", predecessor)
        self.cli("review-round", *delta, "--run-id", "verified-delta")
        self.rebase(separate_fix=True)
        self.assertIn("--resolves earlier-findings", self.record(rc=1))
        self.cli("review-round", *delta, "--run-id", "verified-delta", "--resolves", "earlier-findings")
        self.record("--delta-from", self.git("rev-parse", "HEAD^"))
        self.assertIn("action: land now", self.land())

        self.cli("review-round", *review, "--head", predecessor, "--run-id", "late-findings",
                 "--result", "findings", "--finding-class", "security")
        self.assertIn("--resolves late-findings", self.land(rc=3))
