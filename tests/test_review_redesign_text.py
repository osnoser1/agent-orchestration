"""Printed review-round actions at stop-and-redesign and on the last fix round before the cap."""

from tests._isolation import isolate_module
from tests.test_retro_stack import RetroWorkspace

setUpModule = isolate_module

BLOCKERS = "regression vs base, security, data loss, false pass or hang"


class ReviewRedesignTextTests(RetroWorkspace):
    def record(self, ref, run, *extra):
        rc, out = self.orch("review-round", "--repo", "app", "--ref", ref, "--run-id", run, *extra)
        self.assertEqual(rc, 0, out)
        return next(line for line in reversed(out.splitlines()) if line.startswith("action:"))

    def test_stop_and_redesign_before_the_cap_prints_the_single_final_review(self):
        for result in ("design-gap", "regression"):
            action = self.record(f"PR-{result}", "r1", "--result", result)
            self.assertTrue(action.startswith("action: stop-and-redesign; start no fix round"), action)
            self.assertIn("one final review", action)
            self.assertIn(BLOCKERS, action)
            self.assertIn("orch.py select --role reviewer --ref PR-" + result, action)
            self.assertIn("if it is clean, record it with review-round --resolves r1 and run land-check", action)
            self.assertIn("if it finds anything, close or park the PR, keep the base behavior, "
                          "and file a redesign issue with the round evidence", action)
            self.assertNotIn("report the finding and round evidence to the orchestrator", action)

    def test_stop_and_redesign_keeps_the_escalation_step(self):
        action = self.record("PR-1", "r1", "--result", "design-gap")
        self.assertIn("; run orch.py escalate --role implementer --ref PR-1", action)

    def test_the_cap_still_prints_the_cap_command(self):
        self.assets.write_text("preferences: {review: {max_rounds: 1, stop_on_regression: false}}\n")
        action = self.record("PR-2", "r1", "--result", "regression")
        self.assertTrue(action.startswith("action: run orch.py review-round --cap --ref PR-2"), action)
        self.assertNotIn("last fix round", action)

    def test_last_fix_round_before_the_cap_is_marked_and_earlier_ones_are_not(self):
        hint = "last fix round before the cap: fix only the blocking findings and defer new design rows"
        first = self.record("PR-3", "r1", "--finding-class", "security")
        second = self.record("PR-3", "r2", "--finding-class", "security")
        self.assertNotIn("last fix round", first)
        self.assertIn(hint, second)
        self.assertTrue(second.startswith("action: fix the findings and re-review the delta"), second)

    def test_hint_follows_the_configured_cap_and_ignores_nonblocking_rounds(self):
        self.assets.write_text("preferences: {review: {max_rounds: 2}}\n")
        self.assertIn("last fix round before the cap", self.record("PR-4", "r1", "--finding-class", "data-loss"))
        self.assets.write_text("preferences: {review: {max_rounds: 5}}\n")
        for n in range(1, 5):
            action = self.record("PR-5", f"r{n}", "--finding-class", "security")
            self.assertEqual("last fix round" in action, n == 4, action)
        action = self.record("PR-6", "r1", "--finding-class", "follow-up")
        self.assertNotIn("last fix round", action)
