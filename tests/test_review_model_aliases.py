"""Reviewer model identity across catalog and harness spellings."""

import json
import unittest

from tests._isolation import isolate_module
from tests._orch_test_support import orch
from tests.test_land_receipts import ReceiptFixture

setUpModule = isolate_module


class ReviewModelAliases(ReceiptFixture, unittest.TestCase):
    def add_models(self, *entries):
        fixture = self.catalog.read_text()
        self.catalog = self.root / "review-models.yaml"
        self.catalog.write_text(fixture + "".join(
            f"  - id: {model}\n    name: {model!r}\n    family: {family}\n"
            "    rating: rated\n    cost: normal\n    scores: {high: 80}\n"
            for model, family in entries
        ))

    def review_as(self, implementer, reviewer, *, rc=0):
        return self.cli("review-round", "--repo-dir", str(self.checkout), "--ref", self.ref, *self.range,
                        "--result", "clean", "--evidence", "checks:green", "--run-id", "cross",
                        "--implementer", implementer, "--reviewer", f"pool-b:{reviewer}@high", rc=rc)

    def test_unknown_tagged_reviewer_is_rejected(self):
        self.add_models(("coder-b:latest", "family-b"))
        self.scope()
        self.assertIn("model required", self.review_as("engine-a", "engine-a:latest", rc=1))
        self.assertNotIn('"event":"review-round"', self.ledger.read_text())

    def test_distinct_models_preserve_base_review_landing_and_selection(self):
        pairs = (
            (("qwen3-coder:latest", "qwen"), ("gpt-oss:latest", "openai")),
            (("llama-4", "llama"), ("mistral-4", "mistral")),
            (("routed-author", "family-a"), ("vendor/routed-reviewer:stable", "family-b")),
        )
        self.add_models(*(entry for pair in pairs for entry in pair))
        for (author, author_family), (reviewer, reviewer_family) in pairs:
            self.ledger.unlink(missing_ok=True)
            self.cli("scope", "--repo", str(self.checkout), "--base", self.base, "--ref", self.ref,
                     "--author", f"pool-a:{author}@high", "--author-role", "implementer")

            with self.subTest(author=author, command="review-round"):
                self.assertTrue(self.review_as(author, reviewer).endswith("action: review complete\n"))

            # Load a historical receipt whose identity and family were recorded before canonicalization.
            rows = [row for line in self.ledger.read_text().splitlines()
                    if (row := json.loads(line)).get("event") != "review-round"]
            rows.append({"event": "review-round", "repo": "example", "ref": self.ref, "run_id": "historical",
                         "role": "reviewer", "base": self.base, "head": self.head, "dirty": False,
                         "provider": "pool-b", "model": reviewer, "family": reviewer_family, "effort": "high",
                         "implementer": author, "author_family": author_family, "relation": "cross-family",
                         "evidence": ["checks:green"], "result": "clean"})
            self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rows))
            with self.subTest(author=author, command="land-check"):
                self.assertTrue(self.land(risk="low").endswith("action: land now\n"))
            with self.subTest(author=author, command="select"):
                out = self.cli("select", "--role", "reviewer", "--risk", "high", "--complexity", "standard",
                               "--implementer", author, "--available", f"pool-a:{author},pool-b:{reviewer}")
                route = ":" if ":" in reviewer else "/"
                self.assertIn(f"action: dispatch reviewer pool-b{route}{reviewer} @ high", out)

    def test_whole_identity_and_declared_namespace_only(self):
        first = {"id": "engine-6.2", "aliases": ["engine", "shared"], "family": "family-a", "provider": "host"}
        second = {"id": "other:latest", "aliases": ["shared"], "family": "family-b"}
        catalog = {"models": [first, second]}
        resolve = orch._sibling_module("orch_review_models").resolve_review_model
        for name in ("ENGINE-6.2", "engine-6-2", "Engine", "HOST:engine-6-2", "family-a/engine"):
            with self.subTest(name=name):
                self.assertIs(resolve(catalog, name), first)
        for name in ("unknown/engine", "unknown:other:latest", "host/family-a/engine", ":engine",
                     "engine-6.2-latest", "engine-6_2", "shared"):
            with self.subTest(name=name):
                self.assertIsNone(resolve(catalog, name))

    def test_explicit_vendor_alias_cannot_be_independent(self):
        original = {"id": "claude-opus-5-5", "family": "anthropic"}
        duplicate = {"id": "anthropic.claude-opus-5-5", "family": "bedrock"}
        models = orch._sibling_module("orch_review_models")
        self.assertFalse(models.same_model(original, duplicate))
        original["aliases"] = [duplicate["id"]]
        self.assertTrue(models.same_model(original, duplicate))
        self.add_models((duplicate["id"], duplicate["family"]))
        self.catalog.write_text(self.catalog.read_text().replace(
            "  - id: engine-a\n", "  - id: engine-a\n    aliases: [anthropic.claude-opus-5-5]\n"))
        self.assertIn("aliases the implementer model", self.review_as("engine-a", duplicate["id"], rc=1))

    def test_alias_refusal_prints_recovery_commands(self):
        self.add_models(("engine.a", "family-b"))
        out = self.review_as("engine-a", "engine.a", rc=1)
        self.assertIn("select --role reviewer --implementer engine-a", out)
        self.assertIn("review-round --repo-dir", out)
        self.assertIn('--reviewer "$REVIEWER"', out)

    def test_implementer_alias_cannot_claim_another_family(self):
        fixture = self.catalog.read_text().replace("  - id: engine-a\n", "  - id: engine-6.2-a\n    aliases: [engine-a, original-engine, mirror/engine-6-2-a-2026-12-13]\n")
        for candidate in ("engine-6-2-a", "mirror/engine-6-2-a-2026-12-13", "original-engine"):
            with self.subTest(candidate=candidate):
                self.catalog = self.root / "review-models.yaml"
                self.catalog.write_text(fixture + f"""
  - id: {candidate}
    name: Hosted Engine
    family: family-b
    rating: rated
    cost: normal
    scores: {{high: 80}}
""")
                self.ledger.unlink(missing_ok=True)
                self.cli("scope", "--repo", str(self.checkout), "--base", self.base, "--ref", self.ref,
                         "--author", "pool-a:engine-6.2-a@high", "--author-role", "implementer")
                args = ["--repo-dir", str(self.checkout), "--ref", self.ref, *self.range,
                        "--result", "clean", "--evidence", "checks:green", "--implementer", "engine-6.2-a"]
                out = self.cli("review-round", *args, "--run-id", "alias", "--reviewer", f"pool-b:{candidate}@high", rc=1)
                self.assertIn("aliases the implementer model", out)
                self.cli("review-round", *args, "--run-id", "distinct", "--reviewer", "pool-b:engine-b@high")
                self.assertIn("review receipt: cross-family", self.land())

                # Check a receipt produced before alias identity was enforced at recording.
                rows = [json.loads(line) for line in self.ledger.read_text().splitlines()]
                prior_review = next(row for row in rows if row.get("run_id") == "distinct")
                prior_review["model"] = candidate
                self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rows))
                self.assertIn("select --role reviewer", self.land(rc=3))
