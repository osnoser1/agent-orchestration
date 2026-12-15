"""Production policy, reporting, and retro reservations."""

import json
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from tests._isolation import isolate_module  # noqa: E402
from tests.test_retro_stack import NOW, RetroWorkspace  # noqa: E402

setUpModule = isolate_module


class ProductionReportingRetroTests(RetroWorkspace):
    def setUp(self):
        super().setUp()
        self.git("init", "-q")
        self.git("remote", "add", "origin", "https://example.invalid/repo.git")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-qm", "base")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")

    def set_policy(self, text):
        (self.root / ".agents").mkdir(exist_ok=True)
        (self.root / ".agents/orchestration.md").write_text(text, encoding="utf-8")

    def friction(self, severity="P3", ref="PR-7", now=NOW):
        return self.orch("log", "--event", "friction", "--repo", "app", "--category", "no-ops", "--severity", severity,
                         "--ref", ref, "--note", "fixture observation", now=now)

    def test_production_respects_landing_window_and_incident(self):
        self.set_policy("- Prod: deploy/live/**; production.example.invalid\n- Prod-changes: direct-on-incident\n")
        cmd = ("prod-check", "--target", "deploy/live/service")
        rc, out = self.orch(*cmd)
        self.assertEqual(rc, 3, out)
        self.assertIn("wait for the carrying PR", out)
        window = ("--landed", "--observation-until", "2026-11-20T22:00:00Z")
        rc, out = self.orch(*cmd, *window)
        self.assertEqual(rc, 3, out)
        self.assertEqual(self.orch(*cmd, *window, "--window-approved")[0], 0)
        self.assertIn("action: delegate", self.orch(*cmd, "--landed")[1])
        self.assertIn("action: act directly", self.orch(*cmd, "--active-incident", "INC-1")[1])

    def test_production_classification_fails_closed_on_bad_inputs(self):
        self.set_policy("- Prod: deploy/live/**; production.example.invalid\n- Prod-changes: direct-on-incident\n")
        for target in ("./deploy/live/app", r".\deploy\live\app", r"deploy\./tmp/../live//app",
                       "PRODUCTION.EXAMPLE.INVALID", "PRODUCTION.EXAMPLE.INVALID."):
            with self.subTest(target=target):
                rc, out = self.orch("prod-check", "--target", target)
                self.assertEqual(rc, 3, out)
                self.assertIn("wait for the carrying PR", out)
        self.set_policy("- Prod: production.example.invalid.\n- Prod-changes: direct-on-incident\n")
        cmd = ("prod-check", "--target", "production.example.invalid")
        self.assertEqual(self.orch(*cmd, "--repo", self.root / "missing")[0], 2)
        self.assertEqual(self.orch(*cmd, "--active-incident", "   ")[0], 1)
        local_now = "2026-11-20T22:00:00-05:00"
        self.assertEqual(self.orch(*cmd, "--landed", "--observation-until", "2026-11-20T23:00:00", now=local_now)[0], 1)
        rc, out = self.orch(*cmd, "--landed", "--observation-until", "2026-11-21T04:00:00+00:00", now=local_now)
        self.assertEqual(rc, 3, out)
        self.assertIn("observe until", out)

    def test_production_explicit_plan_and_owner_approvals(self):
        self.set_policy("- Prod: production.example.invalid\n- Prod-changes: ask\n- Prod-window-override: allow\n")
        cmd = ("prod-check", "--target", "production.example.invalid", "--plan-exception",
               "--observation-until", "2026-11-20T20:00:00-05:00")
        self.assertIn("ask the owner to authorize", self.orch(*cmd)[1])
        self.assertIn("action: delegate", self.orch(*cmd, "--change-approved")[1])
        self.set_policy("- Prod: invalid target with spaces\n")
        self.assertEqual(self.orch(*cmd, "--change-approved")[0], 3)

    def test_reporting_propagates_language_and_suppresses_duplicate_acks(self):
        self.assets.write_text("preferences: {owner_language: es}\n", encoding="utf-8")
        rc, out = self.orch("report", "--event", "ready-1", "--kind", "update", "--conversation-language", "en")
        self.assertEqual(rc, 0, out)
        self.assertIn("action: report once in es", out)
        self.assertTrue(self.orch("report", "--event", "ready-1", "--kind", "update")[1].endswith("action: none\n"))
        self.assertTrue(self.orch("report", "--event", "release-1", "--kind", "resource-release")[1].endswith("action: none\n"))
        self.assertEqual(self.rows()[-1]["kind"], "resource-release")
        self.set_policy("- Owner-language: en\n- Report-acks: true\n")
        self.assertIn("action: report once in es", self.orch("report", "--event", "ack-1", "--kind", "ack")[1])
        self.assertIn("action: none", self.orch("report", "--event", "no-reply-1", "--kind", "no-reply")[1])
        self.assets.write_text("preferences: {owner_language: null}\n")
        self.assertIn("action: report once in en", self.orch("report", "--event", "ready-2", "--kind", "update", "--conversation-language", "es")[1])
        self.set_policy("- Report-acks: true\n")
        args = ("report", "--event", "ready-3", "--kind", "update", "--conversation-language", "es")
        self.assertEqual(self.orch(*args, "--repo", self.root / "missing")[0], 2)
        self.assertIn("action: report once in es", self.orch(*args)[1])

    def test_launch_validates_conversation_language_and_resolves_target_policy(self):
        target = self.root / "target"
        (target / ".agents").mkdir(parents=True)
        (target / ".agents/orchestration.md").write_text("- Owner-language: es\n")
        self.assets.write_text("preferences: {owner_language: null}\n")
        spec = self.root / "example.launch.yaml"
        payload = self.root / "payload.json"
        (self.root / "brief.md").write_text("A brief.\n")
        spec.write_text(f"version: 1\nrole: implementer\ntitle: Example\nrepo: {target}\nbrief: brief.md\n"
                        "rubric: {size: 0, uncertainty: 0, deps: 0, consequences: 0, verification: 0, coordination: 0}\n")
        args = ("launch", spec, "--out", payload, "--no-probe", "--available", "codex:gpt-6-2-sol", "--conversation-language")
        self.assertEqual(self.orch(*args, "bad tag")[0], 1)
        self.assertFalse(payload.exists())
        rc, out = self.orch(*args, "en")
        self.assertEqual(rc, 0, out)
        self.assertIn("OWNER_LANGUAGE: es", json.loads(payload.read_text())["message"])

    def test_retro_gap_rechecks_at_claim_and_severe_friction_bypasses(self):
        old = self.orch("log", "--event", "retro", "--phase", "start", "--repo", "app", now="2026-11-20T20:00:00Z")[1]
        claim = old.strip().split("--claim ")[-1]
        self.orch("log", "--event", "retro", "--repo", "app", "--claim", claim, now="2026-11-20T20:05:00Z")
        for i in range(3):
            self.friction(ref=f"PR-{i}")
        self.assertIn("minimum gap", self.orch("retro-check", "--repo", "app")[1])
        self.assertIn("minimum gap", self.orch("log", "--event", "retro", "--phase", "start", "--if-due", "--repo", "app")[1])
        self.friction("P1")
        self.assertIn("action: run retro", self.orch("retro-check", "--repo", "app")[1])

    def test_retro_applies_checkout_policy_to_its_own_repo(self):
        self.set_policy('- Repo-name: other\n- Retro: {"min_gap_hours":48,"max_groups_per_day":1,"bypass_severity":"off"}\n')
        self.friction("P0")
        check = ("retro-check", "--repo", "app")
        self.assertIn("action: run retro", self.orch(*check)[1])
        self.assertEqual(self.orch(*check, "--repo-dir", self.root / "missing")[0], 1)
        self.assertIn("ok: no retro", self.orch(*check, "--repo-dir", self.root)[1])
        self.assertIn("action: run retro", self.orch("log", "--event", "retro", "--phase", "start", "--if-due", "--repo", "app")[1])

    def test_retro_gap_counts_expired_starts_and_zero_disables_gap(self):
        self.assets.write_text("preferences: {retro: {min_gap_hours: 12, bypass_severity: 'off'}}\n")
        start = ("log", "--event", "retro", "--repo", "app", "--phase", "start")
        check = ("retro-check", "--repo", "app")
        for i in range(3):
            self.friction("P0", ref=f"PR-{i}", now="2026-11-20T08:00:00-05:00")
        claim = self.orch(*start, now="2026-11-20T09:00:00-05:00")[1].strip().split("--claim ")[-1]
        self.assertIn("minimum gap", self.orch(*check, now="2026-11-20T23:00:00+02:00")[1])
        self.assertIn("minimum gap", self.orch(*start, "--if-due", now="2026-11-20T23:00:00+02:00")[1])
        self.orch("log", "--event", "retro", "--repo", "app", "--claim", claim, "--defer-rows", "1,2,3",
                  now="2026-11-20T09:01:00-05:00")
        self.assets.write_text("preferences: {retro: {min_gap_hours: 0, bypass_severity: 'off'}}\n")
        self.assertIn("action: run retro", self.orch(*check, now="2026-11-20T13:55:00Z")[1])

    def test_retro_link_reconciles_old_reservation_without_counting_it_today(self):
        self.assets.write_text("preferences: {retro: {max_groups_per_day: 1}}\n")
        first = "2026-11-20T16:10:00-05:00"
        later = "2026-11-21T22:15:00+01:00"
        self.friction(now=first)
        start = ("log", "--event", "retro", "--repo", "app", "--phase", "start")
        claim = self.orch(*start, now=first)[1].strip().split("--claim ")[-1]
        args = ("retro-check", "--repo", "app")
        self.assertIn("action: file", self.orch(*args, "--claim", claim, "--file", "group-one", "--rows", "1", "--severity", "P3", now=first)[1])
        self.assertIn("action: dispatch #10", self.orch(*args, "--dispatch", "#10", now=later)[1])
        claim = self.orch(*start, now=later)[1].strip().split("--claim ")[-1]
        filing = (*args, "--claim", claim, "--file", "group-one")
        self.assertIn("ok: linked group-one", self.orch(*filing, "--issue", "#11", now=later)[1])
        self.assertEqual(self.rows()[-1]["ts"], first)
        self.assertIn("new --file", self.orch(*filing, "--rows", "2", now=later)[1])
        self.assertIn("groups: 1 retro group(s)", self.orch(*args, "--dispatch", "#12", now=later)[1])

    def test_retro_releases_reservation_and_rechecks_closed_issues(self):
        self.assets.write_text("preferences: {retro: {max_groups_per_day: 1}}\n")
        self.friction("P0")
        start = ("log", "--event", "retro", "--repo", "app", "--phase", "start")
        claim = self.orch(*start)[1].strip().split("--claim ")[-1]
        check = ("retro-check", "--repo", "app")
        group = (*check, "--claim", claim, "--file")
        self.assertIn("action: file", self.orch(*group, "abandoned", "--rows", "1", "--severity", "P3")[1])
        self.assertIn("ok: released", self.orch(*group, "abandoned", "--release")[1])
        self.assertIn("action: file", self.orch(*group, "new-group", "--rows", "1", "--severity", "P3")[1])
        self.assertIn("ok: linked", self.orch(*group, "new-group", "--issue", "#11")[1])
        later = "2026-11-21T05:00:00Z"
        self.assertIn("ok: no retro", self.orch(*check, now=later)[1])
        self.assertIn("action: run retro", self.orch(*check, "--closed-issue", "#11", now=later)[1])
        self.assertIn("action: run retro", self.orch(*start, "--if-due", "--closed-issue", "#11", now=later)[1])

    def test_check_validates_production_reporting_and_retro_settings(self):
        self.assets.write_text("""preferences:
  owner_language: 123
  report_acks: maybe
  prod_changes: bogus
  prod_window_override: bogus
  retro: {max_groups_per_day: 0, min_gap_hours: -5, bypass_severity: P1}
""")
        rc, out = self.orch("check", "--full")
        self.assertEqual(rc, 1, out)
        for key in ("owner_language", "report_acks", "prod_changes", "prod_window_override", "retro.max_groups_per_day",
                    "retro.min_gap_hours", "retro.bypass_severity"):
            self.assertIn(f"preferences.{key}", out)
        self.set_policy("""- Prod: invalid target
- Prod-changes: bogus
- Prod-window-override: bogus
- Owner-language: 123
- Report-acks: maybe
- Retro: {"min_gap_hours":-5}
""")
        rc, out = self.orch("policy", "--repo", self.root, "--check", "--full")
        self.assertEqual(rc, 1, out)
        for key in ("Prod", "Prod-changes", "Prod-window-override", "Owner-language", "Report-acks", "Retro"):
            self.assertIn(key + ":", out)

    def test_filing_after_dispatch_cap_keeps_open_issue_rows_claimed(self):
        self.assets.write_text("preferences: {retro: {max_groups_per_day: 1}}\n", encoding="utf-8")
        self.friction(ref="PR-1")
        self.friction(ref="PR-2")
        claim = self.orch("log", "--event", "retro", "--repo", "app", "--phase", "start")[1].strip().split("--claim ")[-1]
        base = ("retro-check", "--repo", "app", "--claim", claim)
        self.assertIn("action: file group-one", self.orch(*base, "--file", "group-one", "--rows", "1", "--severity", "P3")[1])
        reservation = self.ledger.read_bytes()
        for issue in ("", "   "):
            with self.subTest(issue=issue):
                rc, out = self.orch(*base, "--file", "group-one", "--issue", issue)
                self.assertEqual(rc, 1, out)
                self.assertEqual(self.ledger.read_bytes(), reservation)
        self.assertIn("ok: linked", self.orch(*base, "--file", "group-one", "--issue", "#11")[1])
        self.assertIn("already linked", self.orch(*base, "--file", "group-two", "--rows", "1", "--severity", "P3")[1])
        self.assertIn("action: dispatch #11", self.orch("retro-check", "--repo", "app", "--dispatch", "#11")[1])
        self.assertIn("action: hold", self.orch("retro-check", "--repo", "app", "--dispatch", "#12")[1])
        self.assertIn("action: file group-two", self.orch(*base, "--file", "group-two", "--rows", "2", "--severity", "P3")[1])
        self.assertIn("ok: linked", self.orch(*base, "--file", "group-two", "--issue", "#12")[1])
        self.assertEqual(self.orch("log", "--event", "retro", "--repo", "app", "--claim", claim)[0], 0)
        rc, out = self.orch("retro-check", "--repo", "app", "--full")
        self.assertEqual(rc, 0, out)
        self.assertNotIn("row 2:", out)
        self.assertNotIn("row 1:", out)
