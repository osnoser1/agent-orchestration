"""Reviewer model identity across catalog and harness spellings."""

import json
import unittest

from tests._isolation import isolate_module
from tests.test_land_receipts import ReceiptFixture

setUpModule = isolate_module


class ReviewModelAliases(ReceiptFixture, unittest.TestCase):
    def test_implementer_alias_cannot_claim_another_family(self):
        fixture = self.catalog.read_text().replace("  - id: engine-a\n", "  - id: engine-6.2-a\n    aliases: [engine-a, original-engine]\n")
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
