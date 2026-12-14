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
        self.policy.write_text("- Repo-name: example\n")
        Path(self.env["AGENT_ORCHESTRATION_ASSETS"]).write_text("preferences: {review: {cross_family_high_risk: true}}\n")
        self.scope()
        self.review("fresh", "pool-a", "engine-peer")
        original = list(map(json.loads, self.ledger.read_text().splitlines()))
        for model, effort in (("vendor/ENGINE.A", "low"), ("engine-a-2026-01-14", "medium"),
                              ("engine-a-latest", "high"), ("engine-a-20260114", "xhigh"),
                              ("engine-a", "max"), ("coordinator+pool/engine-peer", "high")):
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
        self.policy.write_text("- Repo-name: example\n")
        self.scope()
        self.review("old", "pool-a", "engine-peer")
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
        author = {"id": "engine-a"}
        coordinator = {"id": "engine-b", "coordinator": True}
        self.assertFalse(policy.independent(author, coordinator))
        self.assertFalse(policy.independent(coordinator, author))
        self.policy.write_text("- Repo-name: example\n- Review-options: {\"cross_family_high_risk\": true}\n")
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
                          ("anthropic.engine-a-20260114-v1:0", "Vendor"),
                          ("us.anthropic.engine-a-20260114-v1:0", "Region"),
                          ("a:b:engine-a", "Nested"), ("pool:provider:engine-a", "Routed"),
                          ("wrap-engine-a-extra", "Wrapped"), ("wrap-engine-a-extra:custom-v2", "Wrapper tag"),
                          ("engine a", "Space"), ("engine-other", "Engine A")):
            with self.subTest(mid=mid):
                self.catalog.write_text(content.replace("id: engine-b", f'id: "{mid}"').replace("name: Engine B", f"name: {name}"))
                self.assertFalse(policy.independent({"id": "engine-a"}, {"id": mid, "name": name}))
                output = self.cli("select", "--role", "reviewer", "--complexity", "standard", "--risk", "low",
                                  "--implementer", "engine-a", "--available", f"pool-b:{mid}", rc=2)
                self.assertNotIn("dispatch reviewer", output)

        author, reviewer = self.regional_catalog(content)
        self.assertIn("no independent reviewer", self.cli(
            "select", "--role", "reviewer", "--complexity", "standard", "--risk", "low",
            "--implementer", author, "--available", f"pool-a:{reviewer}", rc=2))
        self.assertIn(f'aliases: ["{reviewer}"] on {author}', self.cli("check"))

    def paired_catalog(self, content, author, reviewer, names):
        content = content.replace("id: engine-a", f'id: "{author}"').replace("name: Engine A", f"name: {names[0]}")
        content = content.replace("id: engine-peer", f'id: "{reviewer}"').replace("name: Engine Peer", f"name: {names[1]}")
        self.catalog = self.root / "catalog.yaml"
        self.catalog.write_text(content)
        return author, reviewer

    def regional_catalog(self, content):
        return self.paired_catalog(content, "us.anthropic.engine-a-20260114-v1:0",
                                   "eu.anthropic.engine-a-20260114-v1:0", ("Engine A US", "Engine A EU"))

    def assert_held_at_every_gate(self, author, mid, names):
        self.policy.write_text("- Repo-name: example\n")
        content = self.catalog.read_text()
        self.paired_catalog(content, author, mid, names)
        self.assertIn("no independent reviewer", self.cli(
            "select", "--role", "reviewer", "--complexity", "standard", "--risk", "low",
            "--implementer", author, "--available", f"pool-a:{mid}", rc=2))
        self.cli("scope", "--repo", str(self.checkout), "--base", self.base, "--ref", self.ref,
                 "--author", f"pool-a:{author}@high", "--author-role", "implementer")
        args = ("--implementer", author, "--reviewer", f"pool-a:{mid}@high")
        self.assertIn("different model", self.record("new", self.head, *args, reviewer=None, rc=1))
        self.paired_catalog(content, author, "engine-peer", (names[0], "Engine Peer"))
        self.record("old", self.head, "--implementer", author, "--reviewer", "pool-a:engine-peer@high", reviewer=None)
        self.paired_catalog(content, author, mid, names)
        rows = list(map(json.loads, self.ledger.read_text().splitlines()))
        rows[-1]["model"] = mid
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rows))
        self.assertIn("independent", self.land(risk="low", rc=3))

    def test_routed_models_and_quantization(self):
        independent = orch._sibling_module("orch_review_policy").independent
        entry = lambda value: {"id": value} if isinstance(value, str) else {"id": value[0], "name": value[1]}
        for left, right in ((("ollama:gpt-oss:120b", "GPT-OSS 120B Ollama"), ("lmstudio:gpt-oss:120b", "GPT-OSS 120B LM Studio")),
                            (("pool:gpt-oss:120b", "OSS pool"), ("gpt-oss:120b", "OSS local")),
                            ("gpt-oss:120b-fp16", "gpt-oss:120b-bf16"),
                            ("gpt-oss:120b-fp16", "gpt-oss:120b-iq4_xs"),
                            ("gpt-oss:120b-bf16", "gpt-oss:120b-iq4_xs"),
                            ("google-ai:gemma3:27b", "vertex-ai:gemma3:27b"),
                            ("qwen2.5:team-ft", "qwen2.5:prod-ft"),
                            ("llama3.1:team-ft", "llama3.1:prod-ft"),
                            ("engine_a:custom-v2", "engine_a:custom-v3"),
                            ("google-ai:engine-a", "vertex-ai:engine-a"),
                            ("engine-a:custom-v2", "engine-a:custom-v3"),
                            ("engine-a:free-tier", "engine-a:batch-mode"),
                            ("pool:engine-a:custom-v2", "pool:engine-a:custom-v3"),
                            ("openrouter:engine-a:team-ft", "openrouter:engine-a:prod-ft"),
                            ("us.meta.llama3-1-70b-instruct-v1:0", "eu.meta.llama3-1-70b-instruct-v1:0"),
                            ("apac.anthropic.engine-a-20260114-v1:0", "global.anthropic.engine-a-20260114-v1:0"),
                            ("google-ai:engine-a", "google-ai:engine-b"),
                            ("qwen3:30b-a3b-q4_K_M", "qwen3:30b-a3b-q8_0"),
                            ("grok:beta-2", "o3:beta-2")):
            with self.subTest(left=left, right=right):
                self.assertFalse(independent(entry(left), entry(right)))
        for left, right in (("pool:provider:engine-a", "pool:provider:engine-b"),
                            ("qwen3:30b", "qwen3:8b"),
                            ("gpt-oss:20b", "gpt-oss:120b"),
                            ("qwen3:30b-a3b-q4_K_M", "qwen3:32b-a3b-q8_0"),
                            ("engine-a", "wrap-engine-ab-extra"),
                            ("qwen3:30b-a3b-q4_custom", "qwen3:30b-a3b-q8_custom")):
            with self.subTest(left=left, right=right):
                self.assertTrue(independent({"id": left, "family": "one"}, {"id": right, "family": "two"}))

    def test_check_suggests_aliases_for_wrapped_ids(self):
        content = self.catalog.read_text().replace("id: engine-peer", "id: wrap-engine-a-extra")
        content = content.replace("id: engine-b", 'id: "pool:provider:engine-a"')
        self.catalog = self.root / "catalog.yaml"
        self.catalog.write_text(content)
        output = self.cli("check")
        self.assertEqual(output.count("warning:"), 1)
        self.assertIn('aliases: ["pool:provider:engine-a", "wrap-engine-a-extra"] on engine-a', output)
        self.assertIn("counts them as engine-a, with no override", output)
        self.assertNotIn("rename", output)

    def test_check_caps_overlapping_id_warnings(self):
        content = self.catalog.read_text()
        entry = content[content.index("  - id: engine-a"):content.index("  - id: engine-b")]
        self.catalog = self.root / "catalog.yaml"
        self.catalog.write_text(content + "".join(
            entry.replace("engine-a", f"unit-{i}{suffix}") for i in range(orch.CAP + 1) for suffix in ("", "-extra")))
        self.assertIn("1 more (rerun with --full)", self.cli("check"))
        self.assertEqual(self.cli("check", "--full").count("overlapping IDs"), orch.CAP + 1)

    def test_low_author_does_not_prompt_for_threshold_override(self):
        assets = Path(self.env["AGENT_ORCHESTRATION_ASSETS"])
        assets.write_text("providers:\n  - id: pool-a\n    status: low\n")
        output = self.cli("select", "--role", "reviewer", "--complexity", "standard", "--risk", "low",
                          "--implementer", "engine-a", "--available", "pool-a:engine-a",
                          "--fail-on-low", "--full", rc=2)
        self.assertIn("no independent reviewer available", output)
        self.assertIn("pool-a:engine-a: not independent", output)

    def test_gated_author_cannot_unlock_a_review(self):
        assets = Path(self.env["AGENT_ORCHESTRATION_ASSETS"])
        for setting, cost in (("pay_per_use: true", "normal"), ("policy: avoid", "normal"),
                              ("policy: normal", "emergency")):
            with self.subTest(setting=setting, cost=cost):
                if cost == "emergency":
                    content = self.catalog.read_text().replace("cost: normal", "cost: emergency", 1)
                    self.catalog = self.root / "catalog.yaml"
                    self.catalog.write_text(content)
                assets.write_text(f"preferences: {{pay_per_use: ask}}\nproviders:\n  - id: pool-a\n    {setting}\n")
                output = self.cli("select", "--role", "reviewer", "--complexity", "standard", "--risk", "low",
                                  "--implementer", "engine-a", "--available", "pool-a:engine-a", rc=2)
                self.assertIn("no independent reviewer available", output)

    def test_tags_do_not_identify_the_model_or_replace_provider_prefixes(self):
        policy = orch._sibling_module("orch_review_policy")
        author = {"id": "openrouter/claude-opus-5-5:thinking", "family": "one"}
        reviewer = {"id": "openrouter/gpt-6-2-sol:thinking", "family": "two"}
        self.assertTrue(policy.independent(author, reviewer))
        self.assertTrue(policy.independent({"id": "codex:gpt-6.3-astra"}, {"id": "codex:gpt-6.2-sol"}))
        self.assertFalse(policy.independent({"id": "codex:gpt-6.3-astra"}, {"id": "other:gpt-6-3-astra"}))
        for route, mid in (("codex:gpt-6.3-astra", "gpt-6-3-astra"),
                           ("pi:google-ai-ultra/gemini-4-neon", "gemini-4-neon")):
            with self.subTest(route=route):
                model = {"id": mid}
                self.assertEqual(orch.resolve_implementer({"models": [model]}, route), model)
                self.assertFalse(policy.independent(model, {"id": route}))
                self.assertTrue(policy.independent(reviewer, {"id": route}))

    def test_tagged_self_review_cannot_be_recorded_or_used_for_landing(self):
        self.policy.write_text("- Repo-name: example\n")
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

    def test_bare_and_regional_self_review_cannot_be_recorded_or_used_for_landing(self):
        self.policy.write_text("- Repo-name: example\n")
        self.scope()
        self.review("old", "pool-a", "engine-peer")
        mid = "us.anthropic.engine-a-20260114-v1:0"
        content = self.catalog.read_text().replace("id: engine-peer", f'id: "{mid}"')
        self.catalog = self.root / "catalog.yaml"
        self.catalog.write_text(content)
        self.assertIn("different model", self.record("new", self.head, reviewer=f"pool-a:{mid}@high", rc=1))
        rows = list(map(json.loads, self.ledger.read_text().splitlines()))
        rows[-1]["model"] = mid
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rows))
        self.assertIn("independent", self.land(risk="low", rc=3))

    def test_regional_self_review_cannot_be_recorded_or_used_for_landing(self):
        self.assert_held_at_every_gate("us.anthropic.engine-a-20260114-v1:0", "eu.anthropic.engine-a-20260114-v1:0",
                                       ("Engine A US", "Engine A EU"))

    def test_routed_size_tag_self_review_is_held_at_every_gate(self):
        self.assert_held_at_every_gate("ollama:gpt-oss:120b", "lmstudio:gpt-oss:120b",
                                       ("GPT-OSS 120B Ollama", "GPT-OSS 120B LM Studio"))

    def test_exhausted_self_does_not_hide_paid_peer(self):
        assets = Path(self.env["AGENT_ORCHESTRATION_ASSETS"])
        assets.write_text("preferences: {pay_per_use: ask}\nproviders:\n  - id: pool-a\n    status: exhausted\n"
                          "    exhausted_until: 2026-11-21T23:00:00+00:00\n  - id: pool-b\n    pay_per_use: true\n")
        for risk in ("low", "high"):
            with self.subTest(risk=risk):
                output = self.cli("select", "--role", "reviewer", "--complexity", "standard", "--risk", risk,
                                  "--implementer", "engine-a", "--available", "pool-a:engine-a,pool-b:engine-b",
                                  "--ref", self.ref, "--now", "2026-11-20T21:00:00Z", rc=3)
                self.assertIn("action: ask the user once", output)
                self.assertNotIn("followups", assets.read_text())

    def test_exhausted_self_offer_never_schedules_review(self):
        assets = Path(self.env["AGENT_ORCHESTRATION_ASSETS"])
        assets.write_text("providers:\n  - id: pool-a\n    status: exhausted\n"
                          "    exhausted_until: 2026-11-21T23:00:00+00:00\n")
        for risk in ("low", "high"):
            with self.subTest(risk=risk):
                output = self.cli("select", "--role", "reviewer", "--complexity", "standard", "--risk", risk,
                                  "--implementer", "engine-a", "--available", "pool-a:engine-a",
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
