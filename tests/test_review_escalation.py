"""CLI coverage for review-round escalation history."""

import json

from tests._isolation import isolate_module
from tests.test_retro_stack import RetroWorkspace

setUpModule = isolate_module


class ReviewEscalationTests(RetroWorkspace):
    def test_blocking_findings_accumulate_across_rounds(self):
        for n in range(1, 4):
            rc, out = self.orch("review-round", "--repo", "app", "--ref", "PR-70", "--run-id", f"r{n}",
                                "--finding-class", "security", "--finding-class", "follow-up=10")
            self.assertEqual(rc, 0, out)
            if n < 3:
                self.assertNotIn("orch.py escalate", out)
            else:
                self.assertIn("orch.py escalate --role implementer --ref PR-70 --current <", out)
                self.assertIn("--cause findings --findings 3", out)

    def test_escalation_uses_selection_receipt_and_deduplicates_round_updates(self):
        rows = [dict(event="select", role="implementer", repo="app", ref="PR-74",
                     effective="pool-a:gpt-6-2-sol@medium"),
                dict(event="review-round", repo="app", ref="PR-74", run_id="r1", result="findings",
                     finding_classes={"security": 1}),
                dict(event="review-round", repo="app", ref="PR-74", run_id="r1", result="findings",
                     finding_classes={"security": 2})]
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rows))
        rc, out = self.orch("review-round", "--repo", "app", "--ref", "PR-74", "--run-id", "r2",
                            "--finding-class", "security")
        self.assertEqual(rc, 0, out)
        self.assertIn("--current pool-a:gpt-6-2-sol@medium --cause findings --findings 3", out)

    def test_configured_threshold_and_redesign_print_escalation(self):
        self.assets.write_text("preferences: {escalation: {findings: 2}, review: {max_rounds: 10}}\n")
        for n in range(1, 3):
            rc, out = self.orch("review-round", "--repo", "app", "--ref", "PR-71", "--run-id", f"r{n}",
                                "--finding-class", "data-loss")
            self.assertEqual(rc, 0, out)
            self.assertEqual("--findings 2" in out, n == 2)
        rc, out = self.orch("review-round", "--repo", "app", "--ref", "PR-72", "--run-id", "r1",
                            "--result", "design-gap")
        self.assertEqual(rc, 0, out)
        self.assertIn("stop-and-redesign", out)
        self.assertIn("--cause findings --findings 0", out)

    def test_escalate_derives_findings_and_explicit_count_wins(self):
        rows = [dict(event="review-round", repo="app", ref="PR-73", run_id="r1",
                     implementer="gpt-6-2-sol", finding_classes={"security": 2, "follow-up": 8}),
                dict(event="review-round", repo="app", ref="PR-73", run_id="r2",
                     implementer="other", finding_classes={"security": 7})]
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rows))
        args = ("escalate", "--role", "implementer", "--ref", "PR-73", "--current", "pool-a:gpt-6-2-sol@medium",
                "--cause", "findings", "--complexity", "standard", "--risk", "low",
                "--available", "pool-a:gpt-6-2-sol", "--dry-run")
        self.assertIn("findings below threshold: 2 < 3", self.orch(*args)[1])
        self.assertIn("findings below threshold: 1 < 3", self.orch(*args, "--findings", "1")[1])
        empty = list(args)
        empty[empty.index("PR-73")] = "PR-empty"
        self.assertIn("findings below threshold: 0 < 3", self.orch(*empty)[1])

