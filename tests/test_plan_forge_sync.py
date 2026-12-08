"""Plan forge synchronization and handoff output."""

from datetime import datetime
import json
import os
import shlex
from pathlib import Path
import unittest

from tests._isolation import isolate_module, run_cli
from tests._plan_items_fixture import PlanItemsFixture, HEADER, ORCH

setUpModule = isolate_module


class PlanItems(PlanItemsFixture, unittest.TestCase):
    def test_handoff_extracts_verified_head_and_redacts_values(self):
        head = "0123456789abcdef0123456789abcdef01234567"
        self.plan.write_text(HEADER + f"- Verified head: `{head}`\n"
                             "- Remaining checks: run the contract suite\n"
                             "- Approvals: rollout to staging; API key: seeded-value\n"
                             "- Artifacts: reports/checks.md\n- Skills: integration-testing\n", encoding="utf-8")
        self.run_orch("item", self.plan, "Check integration", "--needs-owner", "scope for staging")
        self.run_orch("item", self.plan, "Read contract")
        out = self.run_orch("item", "handoff", self.plan)
        for text in (head, "contract suite", "rollout to staging", "scope for staging", "reports/checks.md",
                     "integration-testing", "Read contract"):
            self.assertIn(text, out)
        self.assertNotIn("seeded-value", out)
        self.assertIn("action:", out.splitlines()[-1])

    def test_sync_batches_real_graphql_arguments_by_repo_and_replays_exact_commands(self):
        env, calls = self.fake_forge({
            "demo/app": {1: {"issueState": "CLOSED"}, 2: {"pullState": "MERGED"}, 3: {"issueState": "OPEN"}},
            "demo/library": {7: {"pullState": "CLOSED"}},
        })
        self.assets.write_text("preferences:\n  board:\n    forge_cache_ttl_seconds: 60\n", encoding="utf-8")
        self.plan.write_text(HEADER.replace("# Sample plan\n", "# Sample plan\n\nRepo: demo/app\n"), encoding="utf-8")
        self.run_orch("item", self.plan, "All terminal", "--ref", "#1–#2 demo/library #7", "--state", "queued demo/app #99")
        self.run_orch("item", self.plan, "Mixed refs", "--ref", "#1, #3")
        self.run_orch("item", self.plan, "Open or missing", "--ref", "[#8](https://github.com/demo/library/issues/8)")
        self.assertFalse(self.board(env=env)["lag_count"])
        self.assertFalse(calls.exists(), "board opts in to forge access")
        projected = self.board("--reconcile", env=env)
        self.assertEqual(projected["lag_count"], 1)
        self.assertEqual([r["group"] for r in projected["items"]], ["done", "pending", "pending"])
        self.assertEqual(projected["items"][0]["state"], "queued demo/app #99")
        self.assertEqual([json.loads(line) for line in calls.read_text().splitlines()],
                         [["demo/app", [1, 2, 3]], ["demo/library", [7, 8]]])
        before = self.plan.read_bytes()
        sync = self.run_orch("item", "sync", self.plan, env=env)
        self.assertEqual(self.plan.read_bytes(), before)
        self.assertEqual(sync.count("note: forge"), 1)
        command = shlex.split(sync.splitlines()[0])
        self.assertEqual(command[:3], ["orch.py", "item", "sample"])
        self.assertNotIn(str(self.root), sync)
        p = run_cli(ORCH, *command[1:], cwd=self.root, env=env, capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.board()["items"][0]["ref"], "#1–#2 demo/library #7")
        self.assertEqual([json.loads(line) for line in calls.read_text().splitlines()][2:],
                         [["demo/library", [8]]], "sync reuses the known states and retries the missing ref")

        self.run_orch("item", self.plan, "All terminal", "--state", "queued")
        self.run_orch("item", "sync", self.plan, "--apply", env=env, now="2026-11-20T21:01:00Z")
        self.assertEqual([(r["state"], r["updated_at"]) for r in self.board()["items"]][:2],
                         [("done", "2026-11-20T21:01:00+00:00"), ("pending", "2026-11-20T21:00:00+00:00")])
        self.assertEqual(len(calls.read_text().splitlines()), 5, "TTL elapsed at exactly one minute")

    def test_policy_overrides_preferences_and_offline_sync_leaves_the_plan_intact(self):
        env, calls = self.fake_forge({})
        (self.root / ".agents").mkdir()
        (self.root / ".agents/orchestration.md").write_text(
            '- Board: {"default_repo":"primary/app","stale_hours":2,"state_prefixes":{"pending":["planned"],"done":["shipped"]}}\n',
            encoding="utf-8")
        for providers in (
            "",
            "providers: [{id: pool-a, status: ok}]\n",
            "providers: [{id: pool-a, probe: {kind: codex}}, {id: pool-b, probe: {kind: codex}}]\n",
        ):
            with self.subTest(providers=providers):
                self.plan.write_text(HEADER, encoding="utf-8")
                self.assets.write_text("preferences:\n  board:\n    default_repo: fallback/app\n    stale_hours: 48\n" + providers,
                                       encoding="utf-8")
                self.run_orch("item", self.plan, "Item one", "--repo", self.root, "--ref", "#5")
                by_board = self.board("--repo", self.root)
                self.assertEqual(by_board["items"][0]["state"], "planned")
                self.assertEqual(by_board["items"][0]["group"], "pending")
                self.run_orch("item", self.plan, "Item one", "--state", "done", "--repo", self.root, want=1)
                ts = datetime.fromisoformat("2026-11-20T18:30:00+00:00").timestamp()
                os.utime(self.plan, (ts, ts))
                self.assertTrue(self.board("--repo", self.root)["stale"])
                before = self.plan.read_bytes()
                out = self.run_orch("item", "sync", self.plan, "--repo", self.root, "--apply", env=env)
                self.assertEqual(out.count("note: forge"), 1)
                self.assertEqual(before, self.plan.read_bytes())
        self.assertEqual([json.loads(line) for line in calls.read_text().splitlines()], [["primary/app", [5]]] * 3)

    def test_sync_uses_only_own_refs_and_preserves_named_blockers(self):
        env, calls = self.fake_forge({"demo/app": {12: {"pullState": "MERGED"}, 45: {"pullState": "MERGED"}}})
        self.plan.write_text("Repo: demo/app\n" + HEADER
                             + "| ID | Item | State | PR / issue | Needs owner |\n|---|---|---|---|---|\n"
                             + "| blocked | Migrate schema | blocked by #12 | | no |\n"
                             + "| later | Pending work | pending (after #12 lands) | | no |\n"
                             + "| waiting | In progress | running, waiting for #12 | #45 | no |\n",
                             encoding="utf-8")
        before = self.plan.read_bytes()
        self.assertEqual(self.board("--reconcile", env=env)["lag_count"], 0)
        self.assertEqual(self.run_orch("item", "sync", self.plan, "--apply", env=env), "action: none\n")
        self.assertFalse(calls.exists())
        self.assertEqual(before, self.plan.read_bytes())

    def test_sync_flags_closed_refs_while_waiting_for_review(self):
        env, _ = self.fake_forge({"demo/app": {45: {"pullState": "MERGED"}}})
        self.plan.write_text("Repo: demo/app\n" + HEADER)
        self.run_orch("item", self.plan, "Review pending", "--ref", "#45", "--state", "running, waiting for review")
        self.assertIn("1 lagging", self.run_orch("item", "sync", self.plan, env=env))

    def test_sync_leaves_unrecognized_states_untouched(self):
        env, calls = self.fake_forge({"demo/app": {
            45: {"pullState": "MERGED"}, 46: {"pullState": "CLOSED"}, 47: {"pullState": "MERGED"},
        }})
        self.plan.write_text("Repo: demo/app\n" + HEADER
                             + "| ID | Item | State | PR / issue | Needs owner |\n|---|---|---|---|---|\n"
                             + "| a | Localized blocker | bloqueado por #50 | #45 | no |\n"
                             + "| b | Abandoned | dropped, PR closed unmerged | #46 | no |\n"
                             + "| c | Localized completion | hecho | #47 | no |\n", encoding="utf-8")
        before = self.plan.read_bytes()
        self.assertEqual(self.run_orch("item", "sync", self.plan, "--apply", env=env), "action: none\n")
        self.assertEqual(self.plan.read_bytes(), before)
        self.assertFalse(calls.exists())

    def test_missing_forge_states_can_recover_without_waiting_for_cache(self):
        env, calls = self.fake_forge({"demo/app": {4: {"issueState": "CLOSED"}}})
        self.plan.write_text("Repo: demo/app\n" + HEADER, encoding="utf-8")
        self.run_orch("item", self.plan, "Some work", "--ref", "#4 #5", "--needs-owner", "confirm rollout")
        first = self.run_orch("item", "sync", self.plan, "--apply", env=env)
        self.assertIn("note: forge", first)
        Path(env["AO_TEST_FORGE_RESPONSE"]).write_text(json.dumps({"demo/app": {5: {"pullState": "MERGED"}}}), encoding="utf-8")
        second = self.run_orch("item", "sync", self.plan, "--apply", env=env)
        self.assertIn("applied:", second)
        self.assertIn("still need the owner", second)
        self.assertEqual([json.loads(line) for line in calls.read_text().splitlines()], [["demo/app", [4, 5]], ["demo/app", [5]]])

    def test_handoff_keeps_approval_scope_and_redacts_credential_formats(self):
        seeds = [
            ("Google key", "AIza" + "aB1_-" * 7, "{}"),
            ("Slack webhook", "https://hooks.slack.com/services/TDEMO/BDEMO/placeholder", "{}"),
            ("GitLab token", "glpat-fixture-12345678", "{}"),
            ("Slack token", "xapp-fixture-12345678", "{}"),
            ("pass label", "fixture-pass-567", "pass: {}"),
            ("password assignment", "fixture-password-567", "password={}"),
            ("basic header", "fixture-basic-123", "Authorization: Basic {}"),
            ("PEM", "fixture-pem-value", "-----BEGIN RSA PRIVATE KEY-----\n  - {}\n  - -----END RSA PRIVATE KEY-----"),
        ]
        approvals = "- Approvals:\n  - merge authorization: owner\n"
        self.plan.write_text(HEADER + approvals + "- Phase: password reset flow ships next\n" + "".join("  - " + fmt.format(seed) + "\n" for _, seed, fmt in seeds),
                             encoding="utf-8")
        out = self.run_orch("item", "handoff", self.plan)
        self.assertIn("approval: merge authorization: owner", out)
        self.assertIn("phase: password reset flow ships next", out)
        for name, seed, _ in seeds:
            with self.subTest(name=name):
                self.assertNotIn(seed, out)

    def test_handoff_redacts_space_separated_password_values_and_preserves_prose(self):
        self.plan.write_text(HEADER
                             + "- Phase: password reset flow ships next\n"
                             + "- Phase: password reset-flow starts today\n"
                             + "- Phase: fixture --password mockpass42\n"
                             + "- Phase: fixture --password sampleword\n"
                             + "- Phase: fixture --pwd sample_word\n"
                             + "- Phase: fixture --passwd -p otherword\n"
                             + "- Phase: fixture --password anotherword -p extra_word\n"
                             + "- Phase: fixture --pwd 'quoted sample'\n"
                             + "- Phase: fixture -p public\n"
                             + "- Phase: password mockpass73\n"
                             + "- Phase: pwd 'sample words'\n"
                             + "- Phase: passwd mock!value\n", encoding="utf-8")
        out = self.run_orch("item", "handoff", self.plan, "--full")
        for text in ("password reset flow ships next", "password reset-flow starts today",
                     "fixture --password <redacted>", "fixture --pwd <redacted>", "fixture --passwd -p <redacted>",
                     "fixture --password <redacted> -p <redacted>", "fixture -p public",
                     "password <redacted>", "pwd <redacted>", "passwd <redacted>"):
            self.assertIn(f"phase: {text}\n", out)
        for secret in ("mockpass42", "mockpass73", "sample words", "mock!value", "sampleword", "sample_word",
                       "otherword", "anotherword", "extra_word", "quoted sample"):
            self.assertNotIn(secret, out)
