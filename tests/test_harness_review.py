"""Reviewer selection and landing receipts under harness discovery."""

import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from tests.test_land_receipts import ReceiptFixture
from tests._isolation import isolate_module, run_cli
from tests.test_behaviour import INPUTS, SKILL, behaviour

setUpModule = isolate_module


class HarnessReview(ReceiptFixture, unittest.TestCase):
    NATIVE = "local:work-alias,peer:peer-alias"
    OTHER = "remote:engine-b"

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.env = behaviour.fixture_env(self.root)
        self.checkout = self.root / "checkout"
        self.checkout.mkdir()
        self.policy = self.checkout / ".agents/orchestration.md"
        self.policy.parent.mkdir()
        self.policy.write_text('- Repo-name: example\n- Review-options: {"cross_family_high_risk": true}\n')
        self.base, self.head = behaviour.fixture_checkout(self.checkout, self.env)
        behaviour.fixture_target(self.checkout, self.env, self.base)
        self.assets = Path(self.env["AGENT_ORCHESTRATION_ASSETS"])
        self.ledger = self.root / "ledger.jsonl"
        self.catalog = self.root / "catalog.yaml"
        self.catalog.write_text(
            (INPUTS / "catalog.yaml").read_text().replace(
                "    name: Engine A\n", "    name: Engine A\n    aliases: [work-alias]\n"
            ).replace("scores: {high: 65}", "scores: {medium: 61, high: 65, xhigh: 67}", 1)
            + """  - id: engine-peer
    name: Engine Peer
    aliases: [peer-alias]
    family: family-a
    rating: rated
    source: example
    cost: normal
    scores: {high: 65}
    strengths: [code-review]
"""
        )

    def repo_policy(self, *, signal=False, **review):
        text = f"- Repo-name: example\n- Review-options: {json.dumps(review)}\n"
        if signal:
            text += "- Review-signal: status:example-review\n"
        self.configure_target(text)
        if self.ledger.exists():
            self.ledger.unlink()
            self.scope()
            self.review("independent", "peer:peer-alias@high", "--available", self.NATIVE)

    def cli(self, command, *args, harness=None, rc=0):
        harness_arg = ("--harness", harness) if harness else ()
        result = run_cli(SKILL / "scripts/orch.py", *harness_arg, command, *args,
                         "--catalog", str(self.catalog), cwd=self.root, env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, rc, result.stdout + result.stderr)
        return result.stdout

    def scope(self):
        self.cli("scope", "--repo", str(self.checkout), "--base", self.base, "--ref", "EX-7",
                 "--author", "local:work-alias@medium", "--author-role", "implementer")

    def review(self, run, reviewer, *extra):
        return self.cli("review-round", "--repo-dir", str(self.checkout), "--ref", "EX-7", "--run-id", run,
                        "--result", "clean", "--base", self.base, "--head", self.head, "--evidence", "tests:passed",
                        "--implementer", "work-alias", "--reviewer", reviewer, *extra)

    def land(self, available, *extra, harness=None, rc=0):
        discovery = ("--available", available) if available is not None else ()
        return self.cli("land-check", "--repo", str(self.checkout), "--ref", "EX-7", "--risk", "high",
                        "--base", self.base, "--head", self.head, *discovery, *extra, harness=harness, rc=rc)

    def select(self, available, implementer, rc=0):
        return self.cli("select", "--role", "reviewer", "--complexity", "standard", "--risk", "high",
                        "--ref", "EX-7", "--implementer", implementer, "--available", available, "--full", rc=rc)

    def test_single_family_prefers_another_model_and_falls_back_to_same_model_fresh_context(self):
        different = self.select(self.NATIVE, "local:work-alias@medium")
        same = self.select("local:work-alias", "local:work-alias@medium", rc=0)
        self.assertIn("dispatch reviewer peer/peer-alias @ high", different)
        self.assertIn("dispatch reviewer local/work-alias @ medium", same)
        self.assertIn("same-model, fresh context", same)
        self.assertIn("use a fresh review context", different)
        self.assertIn("use a fresh review context", same)
        for hidden in ("family-b", "engine-b", "degraded", "followup"):
            self.assertNotIn(hidden, different)
            self.assertNotIn(hidden, same)
        self.assertFalse(self.assets.exists())

    def test_historical_implementer_names_stay_out_of_selection_output(self):
        output = self.select(self.NATIVE, "historical-pool:engine-b@high")
        self.assertIn("dispatch reviewer", output)
        self.assertIn("previous implementation", output)
        for hidden in ("family-b", "engine-b", "historical-pool"):
            self.assertNotIn(hidden, output)

    def test_high_risk_needs_an_independent_same_family_receipt_on_the_exact_head(self):
        self.repo_policy()
        self.assets.write_text("preferences: {review: {cross_family_high_risk: true}}\n")
        self.scope()
        self.cli("review-round", "--repo-dir", str(self.checkout), "--ref", "EX-7", "--run-id", "self", "--self",
                 "--available", self.NATIVE)
        self.assertIn("request a fresh-context review", self.land(self.NATIVE, rc=3))
        evidence = self.review("independent", "peer:peer-alias@high", "--available", self.NATIVE)
        self.assertIn("review relation: same-family", evidence)
        row = json.loads(self.ledger.read_text().splitlines()[-1])
        self.assertEqual(row["relation"], "same-family")
        receipt = self.land(self.NATIVE)
        self.assertIn("review receipt: same-family;", receipt)
        self.assertNotIn("family-a", receipt)
        self.assertIn("review receipt: same-family", self.land(None))
        with_unknown = f"{self.NATIVE},unknown:unknown-model"
        chosen = self.select(with_unknown, "local:work-alias@medium")
        self.assertIn("use a fresh review context", chosen)
        self.assertIn("review receipt: same-family;", self.land(with_unknown))
        self.assertIn("review receipt: same-family", self.land("unknown:unknown-model"))
        self.assertIn("review receipt: same-family", self.land(f"{self.NATIVE},{self.OTHER}"))
        subprocess.run(["git", "-C", self.checkout, "commit", "--quiet", "--amend", "-m", "change message"],
                       env=self.env, capture_output=True, check=True)
        self.head = subprocess.check_output(["git", "-C", self.checkout, "rev-parse", "HEAD"], env=self.env, text=True).strip()
        self.scope()
        self.assertIn("request a fresh-context review", self.land(self.NATIVE, rc=3))

    def test_scoped_policy_and_assets_can_require_cross_family_in_single_family(self):
        self.repo_policy()
        self.scope()
        self.review("independent", "peer:peer-alias@high", "--available", self.NATIVE)
        self.assets.write_text("harnesses: {native: {preferences: {review: {cross_family_high_risk: true}}}}\n")
        held = self.land(self.NATIVE, harness="native", rc=3)
        self.assertIn("defer this land until discovery exposes another family", held)
        self.assertNotIn("family-a", held)
        self.assertNotIn("family-b", held)
        self.land(self.NATIVE, harness="other")

        self.repo_policy(cross_family_high_risk=True, by_harness={"native": {"cross_family_high_risk": False}})
        self.land(self.NATIVE, harness="native")
        self.assets.write_text("harnesses: {native: {preferences: {review: {cross_family_high_risk: false}}}}\n")
        self.repo_policy(cross_family_high_risk=False, by_harness={"native": {"cross_family_high_risk": True}})
        self.land(self.NATIVE, harness="native", rc=3)

    def test_user_scope_cannot_relax_the_repo_requirement(self):
        self.scope()
        self.assets.write_text("harnesses: {native: {preferences: {review: {cross_family_high_risk: false}}}}\n")
        self.assertIn("request a fresh-context review", self.land(self.NATIVE, harness="native", rc=3))
        self.review("independent", "peer:peer-alias@high", "--available", self.NATIVE)
        multi_family = f"{self.NATIVE},{self.OTHER}"
        self.assertIn("record a cross-family review", self.land(multi_family, harness="native", rc=3))
        self.assertIn("review receipt: same-family;", self.land(self.NATIVE, harness="native"))
        self.repo_policy(cross_family_high_risk=True, by_harness={"native": {"cross_family_high_risk": False}})
        self.assertIn("action: land now", self.land(multi_family, harness="native"))

    def test_t3_detection_preserves_the_multifamily_review_gate_for_codex_threads(self):
        self.scope()
        self.review("independent", "peer:peer-alias@high", "--available", self.NATIVE)
        self.assets.write_text(
            "providers: [{id: local}, {id: peer}, {id: remote}]\n"
            "harnesses: {codex: {providers: {local: {}, peer: {}}}}\n"
        )
        self.env.update(CODEX_THREAD_ID="codex-thread", T3CODE_THREAD_ID="t3-thread")
        multi_family = f"{self.NATIVE},{self.OTHER}"
        self.assertIn("dispatch reviewer remote/engine-b", self.select(multi_family, "local:work-alias@medium"))
        self.assertIn("record a cross-family review", self.land(multi_family, rc=3))

    def test_cross_family_historical_evidence_can_qualify_without_revealing_it(self):
        self.scope()
        self.review("historical", "remote:engine-b@high")
        output = self.land(self.NATIVE)
        self.assertIn("review receipt: cross-family;", output)
        for hidden in ("family-a", "family-b", "engine-b", "remote"):
            self.assertNotIn(hidden, output)

    def test_pending_review_stays_silent_until_discovery_offers_a_match(self):
        self.repo_policy()
        state = "followups: [{kind: preferred-review, ref: EX-7, needs: '!family-a/T4'}]\n"
        self.assets.write_text(state)
        args = ("land-check", "--repo", str(self.checkout), "--ref", "EX-7", "--risk", "high")
        self.assertEqual(self.cli(*args, "--available", self.NATIVE),
                         "advisory: run git fetch origin immediately before land-check to verify the current target\naction: land now\n")
        offered = self.cli(*args, "--available", self.OTHER, rc=3)
        self.assertIn("needs another family at T4", offered)
        self.assertNotIn("family-a", offered)
        self.assertEqual(self.assets.read_text(), state)

    def test_single_family_review_can_attest_on_the_exact_head(self):
        self.repo_policy(signal=True)
        self.assets.write_text("preferences: {review: {cross_family_high_risk: true}}\n")
        self.scope()
        self.review("independent", "peer:peer-alias@high", "--available", self.NATIVE)
        self.log_attestation_roles()
        signal = self.root / "attestation.json"
        evidence = {
            "signal": "status:example-review", "run_id": "independent", "author_run_id": "independent",
            "provider": "peer", "model": "peer-alias", "head": self.head, "posted_by": "reviewer",
        }
        signal.write_text(json.dumps(evidence))
        self.assertIn("review receipt: same-family;", self.land(self.NATIVE, "--attestation", str(signal)))
        self.assertIn("review receipt: same-family;", self.land(f"{self.NATIVE},{self.OTHER}", "--attestation", str(signal)))
        signal.write_text(json.dumps({**evidence, "author_run_id": "implementer"}))
        self.assertIn("verify the independent review attestation", self.land(self.NATIVE, "--attestation", str(signal), rc=3))
        self.repo_policy(signal=True, cross_family_high_risk=True)
        self.log_attestation_roles()
        signal.write_text(json.dumps({**evidence, "head": self.head}))
        self.assertIn("action: land now", self.land(self.NATIVE, "--attestation", str(signal)))
        other = self.land(f"{self.NATIVE},{self.OTHER}", "--attestation", str(signal), rc=3)
        self.assertIn("verify the independent review attestation for this exact head", other)

    def log_attestation_roles(self):
        for role, provider, model, effort in (
            ("implementer", "local", "work-alias", "medium"),
            ("reviewer", "peer", "peer-alias", "high"),
        ):
            effective = f"{provider}:{model}@{effort}"
            self.cli("log", "--event", "select", "--repo", "example", "--ref", "EX-7", "--role", role,
                     "--complexity", "standard", "--risk", "high", "--provider", provider, "--model", model,
                     "--effort", effort, "--requested", effective, "--effective", effective)
