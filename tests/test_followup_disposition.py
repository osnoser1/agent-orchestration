"""Follow-up disposition configuration."""

from tests._isolation import isolate_module
from tests.test_retro_stack import RetroWorkspace

setUpModule = isolate_module


class FollowupDispositionTests(RetroWorkspace):
    def test_followup_target_precedence_and_default(self):
        args = ("review-round", "--ref", "PR-72", "--run-id", "review-1", "--result", "findings",
                "--finding-class", "follow-up=3")
        self.assets.write_text('preferences: {review: {followup_target: "#123"}}\n')
        checkout = self.root / "target"
        (checkout / ".agents").mkdir(parents=True)
        policy = checkout / ".agents/orchestration.md"
        rc, out = self.orch(*args, "--repo-dir", checkout)
        self.assertEqual(rc, 0, out)
        self.assertIn("comment on #123 for minor findings", out)
        policy.write_text('- Review-options: {"followup_target": "#456"}\n')
        self.assertIn("comment on #456 for minor findings", self.orch(*args, "--repo-dir", checkout)[1])
        self.assets.write_text("")
        policy.write_text("")
        self.assertIn("otherwise file one issue per verifiable cause", self.orch(*args, "--repo-dir", checkout)[1])
        self.assets.write_text('preferences: {review: {followup_target: 42}}\n')
        self.assertIn("preferences.review.followup_target", self.orch("check")[1])
