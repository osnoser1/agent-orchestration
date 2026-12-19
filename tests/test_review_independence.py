"""Independent model identity, opt-in path risk and trusted status evidence."""

import json
import unittest
from argparse import Namespace
from pathlib import Path

from tests._isolation import isolate_module, run_cli
from tests._landing_adapter_fixture import LandingAdapterFixture
from tests._orch_test_support import orch
from tests.test_land_receipts import ReceiptFixture, SKILL

setUpModule = isolate_module


class Risk(ReceiptFixture, unittest.TestCase):
    def test_class_only(self):
        self.policy.write_text('- Repo-name: example\n- High risk: class:auto-activating\n'
                               '- Review-options: {"cross_family_high_risk": true}\n')
        path = self.checkout / ".github/workflows/build.yml"
        path.parent.mkdir(parents=True)
        path.write_text("name: build\n")
        self.git("add", str(path))
        self.advance("workflow")
        self.land(risk="low", rc=3)
        self.review("outside", "pool-b", "engine-b")
        self.assertIn("cross-family", self.land(risk="low"))

    def test_class_path_matrix_and_explicit_overrides(self):
        classify = orch._sibling_module("orch_landing_policy")._landing_high_risk
        rules = [{"kind": "class", "value": "auto-activating"}]
        for path in (".gitlab-ci.yml", ".forgejo/workflows/check.yml", ".claude/settings.local.json",
                     ".github/workflows/ci-test.yml", ".github/workflows/test_ci.yml", ".gitea/workflows/test_pr.yml",
                     ".husky/test_hook", ".githooks/test_pre_commit", ".claude/hooks/test_guard.py", "lefthook-test.yml",
                     ".codex/hooks.json", ".pi/extensions/x.ts", ".husky/pre-push", ".githooks/pre-commit",
                     ".pre-commit-config.yaml", "lefthook-local.yml", ".pi/tests/helper.ts", ".codex/README.md",
                     "docs/hooks.md", "tests/workflow.yml", "release.sh", "manifest.json"):
            with self.subTest(path=path):
                base = self.git("rev-parse", "HEAD")
                file = self.checkout / path
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text("changed")
                self.git("add", path)
                self.git("commit", "-qm", "path")
                args = Namespace(base=base, head=self.git("rev-parse", "HEAD"), risk="low")
                self.assertEqual(classify(orch, args, self.checkout, {"High risk": rules}),
                                 not any(word in path for word in ("tests", "docs", "README", "release", "manifest")))
                self.assertFalse(classify(orch, args, self.checkout, {}))
                explicit = [*rules, {"kind": "glob", "value": path}]
                self.assertTrue(classify(orch, args, self.checkout, {"High risk": explicit}))
                args.risk = "high"
                self.assertTrue(classify(orch, args, self.checkout, {}))

    def test_warning_only_for_inactive_class(self):
        self.policy.write_text("- High risk: class:auto-activating\n")
        self.assertIn('"cross_family_high_risk": true', self.cli("policy", "--repo", str(self.checkout)))
        result = run_cli(SKILL / "scripts/orch.py", "check", "--catalog", str(self.catalog),
                         cwd=self.checkout, env=self.env, capture_output=True, text=True)
        self.assertIn('"cross_family_high_risk": true', result.stdout)
        self.policy.write_text(self.policy.read_text() + '- Review-options: {"cross_family_high_risk": true}\n')
        self.assertNotIn("warning:", self.cli("policy", "--repo", str(self.checkout)))


class Status(LandingAdapterFixture, unittest.TestCase):
    def test_pointer(self):
        path, evidence = self.review_attestation("status:review/cross-family/<PR>")
        evidence["signal"] = "status:review/cross-family/7"
        evidence["run_id"] = evidence["author_run_id"] = "policy-update"
        options = ("--attestation", str(path))
        row = next(row for row in map(json.loads, self.ledger.read_text().splitlines())
                   if row.get("run_id") == "policy-update" and row.get("event") == "review-round")
        status = dict(context="review/cross-family/7", state="success", head=self.head,
                      producer="reviewer", run_id="policy-update",
                      description="v1 review=" + orch._sibling_module("orch_landing_policy").status_digest(orch, row))
        for change in (dict(state="failure"), dict(head=self.head[:12]), dict(producer="other"),
                       dict(run_id="other"), dict(description="x" * 141), dict(description="v1 review=" + "0" * 64)):
            evidence["statuses"] = [dict(status, **change), status]
            path.write_text(json.dumps(evidence))
            self.live_attestation.write_text(path.read_text())
            self.assertIn("land-check", self.prepare(*options, rc=3))
        evidence["statuses"] = [dict(status, context="other"), status]
        path.write_text(json.dumps(evidence))
        self.live_attestation.write_text(path.read_text())
        self.prepare(*options)
        self.execute("merge", *options)
        calls = list(map(json.loads, self.calls.read_text().splitlines()))
        self.assertEqual(sum("attestation" in call for call in calls[-4:] if call["operation"] == "read"), 1)
        self.assertEqual(calls[-1]["attestation"], evidence)

    def test_status_requires_trusted_producer_and_attempts(self):
        path, evidence = self.review_attestation("status:review/cross-family/<PR>")
        evidence.update(signal="status:review/cross-family/7", run_id="policy-update", author_run_id="policy-update")
        options = ("--attestation", str(path))
        self.assertIn("orch.py land-check", self.prepare(*options, rc=3))
        path.write_text(json.dumps(evidence))
        self.assertIn("orch.py land-check", self.prepare(*options, rc=3))
        self.live_attestation.write_text(path.read_text())
        self.assertIn("orch.py land-check", self.prepare(*options, rc=3))

    def test_orchestrator_needs_explicit_relay_permission(self):
        path, evidence = self.review_attestation("status:review/cross-family/<PR>")
        report = "https://example.invalid/reports/7"
        rows = list(map(json.loads, self.ledger.read_text().splitlines()))
        row = next(r for r in rows if r.get("run_id") == "policy-update" and r.get("event") == "review-round")
        row["report"] = report
        self.ledger.write_text("".join(json.dumps(r) + "\n" for r in rows))
        digest = orch._sibling_module("orch_landing_policy").status_digest(orch, row)
        status = dict(context="review/cross-family/7", state="success", head=self.head, producer="orchestrator",
                      run_id=row["run_id"], description="v1 review=" + digest)
        evidence.update(signal="status:review/cross-family/7", run_id=row["run_id"], posted_by="orchestrator",
                        report=report, statuses=[status])
        evidence.pop("author_run_id")
        path.write_text(json.dumps(evidence))
        self.live_attestation.write_text(path.read_text())
        options = ("--attestation", str(path))
        self.prepare(*options, rc=3)
        Path(self.env["AGENT_ORCHESTRATION_ASSETS"]).write_text(
            "preferences: {review: {attest: orchestrator-with-run-id}}\n")
        self.prepare(*options)
        self.set_forge(next_head="a" * 40)
        self.execute("merge", *options, rc=3)
        self.assertNotIn("merge", self.operations())

    def test_signal_config(self):
        validate = orch._sibling_module("orch_landing_policy")._review_signal
        for value in ("none", "label:review", "status:independent", "status:review/cross-family/<PR>"):
            self.assertEqual(validate(value), value)
        for value in ("status:review/cross-family/", "label:<PR>", "status:review/cross-family/<pr>"):
            self.assertIsNone(validate(value))


class Identity(ReceiptFixture, unittest.TestCase):
    def test_aliases_do_not_approve(self):
        self.configure_target("- Repo-name: example\n")
        Path(self.env["AGENT_ORCHESTRATION_ASSETS"]).write_text("preferences: {review: {cross_family_high_risk: true}}\n")
        self.scope()
        self.review("fresh", "pool-a", "engine-z")
        original = list(map(json.loads, self.ledger.read_text().splitlines()))
        for model, effort in (("vendor/ENGINE.A", "low"), ("engine-a-2026-01-14", "medium"),
                              ("engine-a-latest", "high"), ("engine-a-20260114", "xhigh"),
                              ("coordinator+pool/engine-z", "high")):
            with self.subTest(model=model, effort=effort):
                self.ledger.write_text("".join(json.dumps(row) + "\n" for row in original))
                candidate = {"model": {"id": f"pool-a:{model}@{effort}", "family": "family-a"}, "score": 60}
                pick = orch._sibling_module("orch_dispatch_reviewer")._pick_reviewer
                self.assertIsNone(pick(orch, [candidate], [candidate], {"id": "engine-a", "family": "family-a"}, 50))
                self.record("alias", self.head, reviewer=f"pool-a:{model}@{effort}", rc=1)
                historical = dict(original[-1], model=model, effort=effort)
                self.ledger.write_text("".join(json.dumps(row) + "\n" for row in [*original[:-1], historical]))
                self.assertNotIn("to verify landing", self.land("--plan"))
                self.land(rc=3)

    def test_low_risk_rejects_self_review_and_accepts_a_new_review(self):
        self.configure_target("- Repo-name: example\n")
        self.scope()
        self.review("old", "pool-a", "engine-z")
        rows = list(map(json.loads, self.ledger.read_text().splitlines()))
        rows[-1]["model"] = "vendor/ENGINE.A"
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rows))
        self.assertIn("independent", self.land(risk="low", rc=3))
        rows[-1].update(implementer="engine-b", author_family="family-b", relation="cross-family")
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rows))
        self.assertIn("independent", self.land(risk="low", rc=3))
        self.review("new", "pool-b", "engine-b")
        self.assertIn("action: land now", self.land(risk="low"))

    def test_catalog_coordinator_cannot_approve(self):
        policy = orch._sibling_module("orch_review_policy")
        author = {"family": "one", "id": "engine-a"}
        coordinator = {"family": "one", "id": "engine-b", "coordinator": True}
        self.assertFalse(policy.independent(author, coordinator))
        self.assertFalse(policy.independent(coordinator, author))
        self.configure_target("- Repo-name: example\n- Review-options: {\"cross_family_high_risk\": true}\n")
        self.scope()
        self.review("old", "pool-b", "engine-b")
        content = self.catalog.read_text().replace("    name: Engine B", "    coordinator: true\n    name: Engine B")
        self.catalog = self.root / "catalog.yaml"
        self.catalog.write_text(content)
        self.assertIn("different model", self.record("new", self.head, rc=1))
        for risk in ("low", "high"):
            self.land(risk=risk, rc=3)
        output = self.cli("select", "--role", "reviewer", "--complexity", "standard", "--risk", "low",
                          "--implementer", "engine-a", "--available", "pool-b:engine-b", "--full", rc=2)
        self.assertIn("pool-b:engine-b: coordinator, cannot review", output)
        self.assertNotIn("not independent", output)

    def test_selection_rejects_catalog_identity_collisions(self):
        policy = orch._sibling_module("orch_review_policy")
        content = self.catalog.read_text()
        self.catalog = self.root / "catalog.yaml"
        for mid, name in (("engine-a:latest", "Snapshot"), ("openrouter/engine-a:free", "Route"),
                          ("openrouter/engine-a:thinking", "Thinking"), ("openrouter/engine-a:beta", "Beta"),
                          ("engine-a:nitro", "Nitro"), ("engine-a:exacto", "Exacto"),
                          ("engine-a:2026-01-14", "Date"), ("engine-a:free-latest", "Free"),
                          ("engine-a:free:latest", "Chained"), ("engine-a:custom-v2", "Custom"),
                          ("engine-a-v1:0", "Revision"), ("provider:engine-a:custom", "Tagged"),
                          ("engine-a-2026-01-14-latest", "Latest"), ("engine_a", "Underscore"),
                          ("engine a", "Space"), ("engine-other", "Engine A")):
            with self.subTest(mid=mid):
                self.catalog.write_text(content.replace("id: engine-b", f'id: "{mid}"').replace("name: Engine B", f"name: {name}"))
                self.assertFalse(policy.independent({"family": "one", "id": "engine-a"}, {"family": "one", "id": mid, "name": name}))
                output = self.cli("select", "--role", "reviewer", "--complexity", "standard", "--risk", "low",
                                  "--implementer", "engine-a", "--available", f"pool-b:{mid}", rc=2)
                self.assertNotIn("dispatch reviewer", output)

    def test_tags_do_not_identify_the_model_or_replace_provider_prefixes(self):
        policy = orch._sibling_module("orch_review_policy")
        author = {"id": "openrouter/claude-opus-5-5:thinking", "family": "one"}
        reviewer = {"id": "openrouter/gpt-6-2-sol:thinking", "family": "two"}
        self.assertTrue(policy.independent(author, reviewer))
        self.assertTrue(policy.independent({"family": "one", "id": "codex:gpt-6.3-astra"}, {"family": "one", "id": "codex:gpt-6.2-sol"}))
        self.assertFalse(policy.independent({"family": "one", "id": "codex:gpt-6.3-astra"}, {"family": "one", "id": "other:gpt-6-3-astra"}))
        for route, mid in (("codex:gpt-6.3-astra", "gpt-6-3-astra"),
                           ("pi:google-ai-ultra/gemini-4-neon", "gemini-4-neon")):
            with self.subTest(route=route):
                model = {"id": mid, "family": "one"}
                self.assertEqual(orch.resolve_implementer({"models": [model]}, route), model)
                self.assertFalse(policy.independent(model, {"family": "one", "id": route}))
                self.assertTrue(policy.independent(reviewer, {"family": "one", "id": route}))

    def test_tagged_self_review_cannot_be_recorded_or_used_for_landing(self):
        self.configure_target("- Repo-name: example\n")
        self.scope()
        self.review("old", "pool-b", "engine-b")
        mid = "openrouter/engine-a:thinking"
        content = self.catalog.read_text().replace("id: engine-b", f'id: "{mid}"')
        self.catalog = self.root / "catalog.yaml"
        self.catalog.write_text(content)
        self.assertIn("different model", self.record("new", self.head, reviewer=f"pool-b:{mid}@high", rc=1))
        rows = list(map(json.loads, self.ledger.read_text().splitlines()))
        rows[-1]["model"] = mid
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rows))
        self.assertIn("independent", self.land(risk="low", rc=3))

    def test_low_ineligible_reviewer_does_not_prompt_for_threshold_override(self):
        assets = Path(self.env["AGENT_ORCHESTRATION_ASSETS"])
        assets.write_text("providers:\n  - id: pool-a\n    status: low\n")
        content = self.catalog.read_text().replace("    name: Engine B", "    coordinator: true\n    name: Engine B")
        self.catalog = self.root / "catalog.yaml"
        self.catalog.write_text(content)
        output = self.cli("select", "--role", "reviewer", "--complexity", "standard", "--risk", "low",
                          "--implementer", "engine-a", "--available", "pool-a:engine-b",
                          "--fail-on-low", "--full", rc=2)
        self.assertIn("no independent reviewer available", output)
        self.assertIn("pool-a:engine-b: coordinator, cannot review", output)

    def test_gated_ineligible_reviewer_cannot_unlock_a_review(self):
        assets = Path(self.env["AGENT_ORCHESTRATION_ASSETS"])
        base_catalog = self.catalog.read_text().replace("    name: Engine B", "    coordinator: true\n    name: Engine B")
        self.catalog = self.root / "catalog.yaml"
        for setting, cost in (("pay_per_use: true", "normal"), ("policy: avoid", "normal"),
                              ("policy: normal", "emergency")):
            with self.subTest(setting=setting, cost=cost):
                text = base_catalog.replace("cost: normal", "cost: emergency") if cost == "emergency" else base_catalog
                self.catalog.write_text(text)
                assets.write_text(f"preferences: {{pay_per_use: ask}}\nproviders:\n  - id: pool-a\n    {setting}\n")
                output = self.cli("select", "--role", "reviewer", "--complexity", "standard", "--risk", "low",
                                  "--implementer", "engine-a", "--available", "pool-a:engine-b", rc=2)
                self.assertIn("no independent reviewer available", output)

    def test_paid_independent_reviewer_remains_askable(self):
        assets = Path(self.env["AGENT_ORCHESTRATION_ASSETS"])
        assets.write_text("preferences: {pay_per_use: ask}\nproviders:\n  - id: pool-b\n    pay_per_use: true\n")
        output = self.cli("select", "--role", "reviewer", "--complexity", "standard", "--risk", "low",
                          "--implementer", "engine-a", "--available", "pool-b:engine-b", rc=3)
        self.assertIn("action: ask the user once", output)

    def test_exhausted_ineligible_reviewer_does_not_hide_paid_peer(self):
        assets = Path(self.env["AGENT_ORCHESTRATION_ASSETS"])
        content = self.catalog.read_text().replace("    name: Engine Z", "    coordinator: true\n    name: Engine Z")
        self.catalog = self.root / "catalog.yaml"
        self.catalog.write_text(content)
        assets.write_text("preferences: {pay_per_use: ask}\nproviders:\n  - id: pool-a\n    status: exhausted\n"
                          "    exhausted_until: 2026-11-21T23:00:00+00:00\n  - id: pool-b\n    pay_per_use: true\n")
        for risk in ("low", "high"):
            with self.subTest(risk=risk):
                output = self.cli("select", "--role", "reviewer", "--complexity", "standard", "--risk", risk,
                                  "--implementer", "engine-a", "--available", "pool-a:engine-z,pool-b:engine-b",
                                  "--ref", self.ref, "--now", "2026-11-20T21:00:00Z", rc=3)
                self.assertIn("action: ask the user once", output)
                self.assertNotIn("followups", assets.read_text())

    def test_exhausted_ineligible_offer_never_schedules_review(self):
        assets = Path(self.env["AGENT_ORCHESTRATION_ASSETS"])
        content = self.catalog.read_text().replace("    name: Engine Z", "    coordinator: true\n    name: Engine Z")
        self.catalog = self.root / "catalog.yaml"
        self.catalog.write_text(content)
        assets.write_text("providers:\n  - id: pool-a\n    status: exhausted\n"
                          "    exhausted_until: 2026-11-21T23:00:00+00:00\n")
        for risk in ("low", "high"):
            with self.subTest(risk=risk):
                output = self.cli("select", "--role", "reviewer", "--complexity", "standard", "--risk", risk,
                                  "--implementer", "engine-a", "--available", "pool-a:engine-z",
                                  "--ref", self.ref, "--now", "2026-11-20T21:00:00Z", rc=2)
                self.assertIn("no independent reviewer", output)
                self.assertNotIn("followups", assets.read_text())

    def test_snapshot_collision_even_across_catalog_families(self):
        policy = orch._sibling_module("orch_review_policy")
        author = {"id": "pool:vendor/model-1.2-latest", "family": "one"}
        other = {"id": "other/model-1-2-2026-03-04", "family": "two"}
        self.assertFalse(policy.independent(author, other))
        self.assertFalse(policy.independent(author, dict(other, id="alias", aliases=["MODEL-1-2"])))
        self.assertTrue(policy.independent(author, dict(other, id="model-1-3")))


class CatalogIdentity(ReceiptFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.rules = orch._sibling_module("orch_review_policy")
        self.assets = Path(self.env["AGENT_ORCHESTRATION_ASSETS"])
        self.local = self.assets.with_name("catalog.local.yaml")

    def load(self, *models):
        self.local.write_text(json.dumps({"models": models}))
        return orch.load_catalog_with_local(self.catalog, self.assets)["models"]

    def pair(self, left, right, expected=False):
        for a, b in ((left, right), (right, left)):
            with self.subTest(author=a, reviewer=b):
                self.assertIs(self.rules.independent(a, b), expected)

    def test_bundled_ordered_pairs_match_main(self):
        """Freeze ordered (author, reviewer, decision) tuples from 51d2b98f."""
        import hashlib
        from itertools import permutations

        models = orch.load_catalog_with_local(orch.DEF_CATALOG, self.assets)["models"]
        results = []
        for a, b in permutations(models, 2):
            self.assertIs(a["_review_vouched"], True)
            self.assertFalse(self.rules._models.routed(a))
            if self.rules.review_family(a) == self.rules.review_family(b):
                self.assertFalse(self.rules.contained(a, b))
            results.append((a["id"], b["id"], self.rules.independent(a, b)))
        self.assertEqual((len(results), sum(row[2] for row in results)), (240, 182))
        self.assertEqual(hashlib.sha256(repr(results).encode()).hexdigest(),
                         "871b2016568d6fb9801d415f6626b90f6a8265e1862cb83d2a248e6ab9d84918")

    def test_local_route_matrix(self):
        region = "anthropic.engine-a-20260114-v1:0"
        cases = {
            "S1": [("engine-a:custom-v2", "engine-a:custom-v3"), ("engine-a:free-tier", "engine-a:batch-mode"),
                   ("pool:engine-a:custom-v2", "pool:engine-a:custom-v3"),
                   ("openrouter:engine-a:team-ft", "openrouter:engine-a:prod-ft")],
            "S2": [("us." + region, prefix + "." + region) for prefix in ("eu", "apac", "global", "us-gov")] +
                  [("us." + region, "engine-a"), (region, "engine-a"),
                   ("us.meta.llama3-1-70b-instruct-v1:0", "eu.meta.llama3-1-70b-instruct-v1:0")],
            "S3": [("ollama:gpt-oss:120b", "lmstudio:gpt-oss:120b"), ("pool:engine-z:30b", "other:engine-z:30b"),
                   ("pool:gpt-oss:120b", "gpt-oss:120b"), ("gpt-oss:120b-fp16", "gpt-oss:120b-bf16"),
                   ("google-ai:gemma3:27b", "vertex-ai:gemma3:27b")],
            "S4": [(x + ":team-ft", x + ":prod-ft") for x in ("qwen2.5", "llama3.1")] +
                  [(x + ":custom-v2", x + ":custom-v3") for x in ("engine_z", "engine.z", "engine z")],
            "S5": [("gpt-oss:120b", "gpt-oss-120b-fp16"), ("qwen3:30b", "qwen3-30b-a3b"),
                   ("ollama:gpt-oss:120b-fp16", "vllm/gpt-oss-120b-bf16"), ("qwen2.5:7b", "qwen2.5-7b-instruct")],
            "S6": [("qwen3:free:latest", "qwen3:nitro:beta"), ("qwen3:30b:free", "qwen3:30b:nitro"),
                   ("o3:tier1:fast", "o3:tier2:slow")],
            "S7": [("bedrock:us." + region, "bedrock:eu." + region),
                   ("us.meta.llama3.1-70b-instruct-v1:0", "eu.meta.llama3.1-70b-instruct-v1:0"),
                   ("us.qwen.qwen2.5-72b-instruct-v1:0", "eu.qwen.qwen2.5-72b-instruct-v1:0"),
                   ("us." + region + ":200k", "eu." + region + ":128k")],
            "801": [("a:b:engine-a", "engine-a"), ("pool:provider:engine-a", "engine-a"),
                    ("google-ai:engine-a", "vertex-ai:engine-a"), ("qwen3:30b-a3b-q4_K_M", "qwen3:30b-a3b-q8_0")],
            "round-3": [("vllm/gpt-oss-120b-fp16", "vllm/gpt-oss-120b-bf16"),
                        ("hf/qwen3-30b-a3b-q4_K_M", "hf/qwen3-30b-a3b-q8_0"),
                        ("gemma3n:e4b-q4_K_M", "gemma3n:e4b-q8_0"),
                        ("proxy/google-ai:engine-a", "proxy/vertex-ai:engine-a"),
                        ("us.anthropic.engine.a-20260114-v1:0", "other-a-model")],
            "A7": [("us-gov.anthropic.engine-a", "eu-west.anthropic.engine-a"),
                   ("US.anthropic.engine-a", "EU.anthropic.engine-a"), ("vendor/qwen3-30b", "vendor/qwen3-8b"),
                   ("ollama:qwen3:30b", "ollama:qwen3:8b"),
                   *[("gpt-oss:120b-" + tag, "gpt-oss:120b-iq4_xs") for tag in ("fp16", "bf16")]],
            "R1": [("engine-a:free:latest", "engine-b"), ("engine-a:free:latest", "engine-b:nitro:latest"),
                   (region + ":200k", "meta.llama-70b-v1:0:200k"), ("pool:qwen3:free", "other:o3:free"),
                   ("us.anthropic.engine.a-20260114-v1:0", "a")],
        }
        for label, pairs in cases.items():
            for x, y in pairs:
                for flag in (False, True):
                    with self.subTest(label=label, x=x, y=y, flag=flag):
                        a = dict(id=x, name="First", family="family-a", review_distinct=flag)
                        b = dict(id=y, name="Second", family="family-b" if label == "R1" else "family-a",
                                 review_distinct=flag, aliases=["engine-b-latest"] if y == "engine-b" else [])
                        if label == "R1":
                            self.pair(a, b, True)
                        entries = {m["id"]: m for m in self.load(a, b)}
                        self.pair(entries[x], entries[y], label == "R1")

    def test_plain_matrix(self):
        for flag in (False, True):
            for x, y in (("fp16", "bf16"), ("fp16", "iq4_xs"), ("bf16", "iq4_xs")):
                for base in ([], [dict(id="gpt-oss-120b", family="family-a")]):
                    models = self.load(*base, *(dict(id="gpt-oss-120b-" + tag, family="family-a", review_distinct=flag)
                                               for tag in (x, y)))
                    self.pair(*models[-2:], flag)
        for x, y, ax, ay in (("engine-a", "engine-a-mini", [], []), ("engine-a", "wrap-engine-a-extra", [], []),
                             ("engine-f", "neon-high", ["neon"], []), ("engine-f", "neon", ["neon-high"], []),
                             ("engine-f", "engine-g", ["neon-high"], ["neon"]),
                             ("engine-f", "engine-g", ["a"], ["b-a-c"]),
                             ("engine-f", "engine-g", ["US.vendor.engine"], ["eu.vendor.engine"])):
            a, b = (dict(id=mid, family="family-a", review_distinct=True, aliases=aliases)
                    for mid, aliases in ((x, ax), (y, ay)))
            entries = {m["id"]: m for m in self.load(a, b)}
            self.pair(entries[x], entries[y])
        for family in ("Google", "google ", "   ", "", None, 1):
            a, b = self.load(dict(id="engine-f", family="google"), dict(id="engine-g", family=family))[-2:]
            self.pair(a, b)
            self.pair(dict(a, _review_vouched=True), dict(b, _review_vouched=True), family in ("Google", "google "))
        for mid in ("gpt-6.3-astra", "llama3.1", "qwen2.5", "deepseek-v3.2"):
            self.assertFalse(self.rules._models.routed(dict(id=mid)))
        for aliases in (1, "alias", [1]):
            self.pair(dict(id="engine-f", aliases=aliases, family="one"), dict(id="engine-g", family="two"))

    def test_merge_provenance(self):
        for flag in (1, "true", False, True):
            models = self.load(dict(id="engine_a", family="family-a", _review_vouched=False),
                               dict(id="engine-y", family="family-a", review_distinct=True),
                               dict(id="engine_y", family="family-a", review_distinct=flag, _review_vouched=True))
            self.assertTrue(all(type(m["_review_vouched"]) is bool for m in models))
            self.assertTrue(models[0]["_review_vouched"])
            self.pair(models[0], models[-1], flag is True)
            self.pair(models[2], models[-1], flag is True)
        for model in (dict(id="engine:a"), dict(id="engine-a", aliases=["pool/engine"]),
                      dict(id="engine-q", name="us.vendor.engine-q:0")):
            loaded = self.load(dict(model, review_distinct=True))
            self.assertFalse(next(m for m in loaded if m["id"] == model["id"])["_review_vouched"])

    def test_routed_name_cannot_vouch_same_family(self):
        models = self.load(dict(id="engine-q", name="us.vendor.engine-q:0", family="family-a", review_distinct=True))
        by_id = {m["id"]: m for m in models}
        self.pair(by_id["engine-q"], by_id["engine-a"])
        self.pair(dict(by_id["engine-q"], family="family-b"), by_id["engine-a"], True)

    def test_board_json_keeps_vouching_internal(self):
        self.load(dict(id="engine-x", family="family-a", name="Engine X"))
        plans = self.root / "plans"
        plans.mkdir()
        result = run_cli(SKILL / "scripts/orch.py", "board", "--json", "--plans-dir", str(plans),
                         "--available", "pool-a:engine-x", cwd=self.root, env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(json.loads(result.stdout)["ok"])
        self.assertNotIn("_review_vouched", result.stdout)

    def test_discovery_normalizes_families(self):
        models = [dict(id="engine-x", family="Google"), dict(id="engine-y", family="google ")]
        self.assertEqual(orch._review_families(models), {"google"})
        self.assertEqual(orch._review_need_label("!google/T2", models), "!google/T2")
        self.assertFalse(orch._model_matches_need(dict(models[1], scores={"high": 80}), "!google/T2"))
