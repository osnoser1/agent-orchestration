import json
from pathlib import Path
from subprocess import PIPE
import tempfile
import unittest

from tests._isolation import isolate_module, run_cli

setUpModule = isolate_module


ORCH = Path(__file__).resolve().parents[1] / "skills/agent-orchestration/scripts/orch.py"
NOW = "2026-11-20T21:00:00Z"
START = "2026-11-20T20:00:00Z"


class ServiceTierTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.assets = self.root / "assets.yaml"
        self.ledger = self.root / "ledger.jsonl"
        self.configure()

    def configure(self, pools="", approval="", flag=""):
        self.assets.write_text(
            f"preferences:\n  ledger: {{usage_enabled: true}}\n{approval}{flag}{pools}", encoding="utf-8")

    def cli(self, command, *args):
        result = run_cli(ORCH, command, *args, "--assets", str(self.assets), "--now", NOW,
                         cwd=self.root, stdout=PIPE, stderr=PIPE, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def rows(self, event):
        return [row for line in self.ledger.read_text(encoding="utf-8").splitlines()
                if (row := json.loads(line)).get("event") == event]

    def snapshot(self, **states):
        plans = self.root / "plans"
        plans.mkdir(exist_ok=True)
        path = plans / "work.threads.json"
        path.write_text(json.dumps({"repo": "project", "threads": [
            {"id": thread, "role": "implementer", "ref": "#42", "state": state}
            for thread, state in states.items()
        ]}), encoding="utf-8")
        return path

    def test_codex_settings_apply_to_next_turn_and_preserve_missing(self):
        path = self.root / "rollout.jsonl"
        snapshot = self.snapshot(**{"worker-a": "running"})

        def event(kind, **fields):
            return {"type": "event_msg", "timestamp": START, "payload": {"type": kind, **fields}}

        def turn(turn_id, *events):
            return [event("task_started", turn_id=turn_id), *events,
                    event("task_complete", turn_id=turn_id)]

        rows = [
            {"type": "session_meta", "payload": {"id": "worker-a", "source": {"subagent": {}}}},
            *turn("unknown"),
            event("thread_settings_applied", thread_settings={"service_tier": "ultrafast"}),
            *turn("fast", event("thread_settings_applied", thread_settings={"service_tier": "default"})),
            *turn("standard"),
        ]
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        for turn_id in ("unknown", "fast", "standard"):
            self.cli("usage", "--from", "codex", "--run-id", turn_id, "--role", "implementer",
                     "--input", str(path), "--ref", "#42")
        self.assertEqual([row.get("service_tier") for row in self.rows("usage")], [None, "ultrafast", "default"])
        out = self.cli("history", "--usage", "--last", "2")
        self.assertIn("note: 1 past unapproved fast run(s) on 1 thread(s)", out)
        self.assertTrue(out.splitlines()[-1].startswith("ok:"), out)
        self.assertEqual(len(self.rows("friction")), 1)
        out = self.cli("history", "--ref", "#42")
        self.assertIn("note: 1 past unapproved fast run(s) on 1 thread(s)", out)
        self.assertTrue(out.splitlines()[-1].startswith("ok:"), out)

        out = self.cli("tick", str(snapshot))
        self.assertNotIn("switch worker-a", out)

    def test_provider_names_approval_and_tick_share_one_friction_row(self):
        pools = "providers:\n  - {id: pool-a, probe: {kind: codex}}\n  - {id: pool-b, probe: {kind: codex}}\n"
        self.configure(pools, "  approved_fast: [pool-a]\n")
        (self.root / "catalog.local.yaml").write_text(
            "quirks:\n  codex: {standard_service_tiers: [default, normal]}\n", encoding="utf-8")
        source = self.root / "t3.json"
        source.write_text(json.dumps({"threads": [
            {"threadId": f"worker-{pool}", "recentRuns": [
                {"runId": f"run-{pool}", "providerInstanceId": pool, "status": "completed",
                 "completedAt": START, "effectiveServiceTier": "priority"}
            ]} for pool in ("pool-a", "pool-b")
        ]}), encoding="utf-8")
        self.cli("usage", "--from", "t3", "--input", str(source))
        snapshot = self.snapshot(**{"worker-pool-a": "running", "worker-pool-b": "running"})
        out = self.cli("tick", str(snapshot))
        self.assertTrue(out.splitlines()[-1].startswith("action: switch worker-pool-b to default"), out)
        self.assertNotIn("switch worker-pool-a", out)
        out = self.cli("history")
        self.assertIn("note: 1 past unapproved fast run(s) on 1 thread(s)", out)
        self.assertTrue(out.splitlines()[-1].startswith("ok:"), out)
        self.assertEqual(len(self.rows("friction")), 1)
        self.configure(pools, flag="  usage: {flag_unapproved_fast: false}\n")
        self.assertNotIn("switch worker", self.cli("history", "--usage"))

    def test_run_audits_respect_conditional_grants_and_ambiguous_context(self):
        self.configure("providers: [{id: pool-a}]\n",
                       "  approved_fast: [{target: pool-a, when: {role: [implementer], complexity: [hard], risk: [high]}}]\n")
        snapshot = self.snapshot(**{"worker-a": "running"})
        for context, ambiguous, denied in (("high", False, False), ("medium", False, True), (None, True, False)):
            for command in (("tick", str(snapshot)), ("history", "--usage")):
                with self.subTest(context=context, command=command[0]):
                    rows = [{"event": "usage", "tier_thread": "worker-a", "role": "implementer", "ref": "#42",
                             "source": "t3", "provider": "pool-a", "service_tier": "fast",
                             "tier_observed_at": START, "observed_at": NOW}]
                    if context:
                        rows.insert(0, {"event": "select", "ts": "2026-11-20T20:05:00Z", "repo": "project", "ref": "#42",
                                        "provider": "pool-a", "role": "implementer", "complexity": "hard", "risk": context})
                    self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
                    out = self.cli(*command)
                    self.assertEqual("ambiguous provider approval" in out, ambiguous, out)
                    self.assertEqual("switch worker-a to default" in out, denied, out)
                    self.assertEqual(len(self.rows("friction")), int(denied), out)

    def test_run_audits_use_the_latest_headroom_before_start(self):
        self.configure("providers: [{id: pool-a, used_percent: 90}]\n",
                       "  approved_fast: [{target: pool-a, when: {min_headroom: 30}}]\n")
        snapshot = self.snapshot(**{"worker-a": "running"})
        sample = {"event": "quota-sample", "provider": "pool-a", "window": "weekly"}
        usage = {"event": "usage", "tier_thread": "worker-a", "source": "t3", "provider": "pool-a",
                 "service_tier": "fast", "tier_observed_at": START, "observed_at": NOW}
        for used, ambiguous, denied in ((60, False, False), (80, False, True), (None, True, False)):
            for command in (("tick", str(snapshot)), ("history", "--usage")):
                with self.subTest(used=used, command=command[0]):
                    rows = [{**sample, "ts": NOW, "used_percent": 90},
                            {**sample, "ts": START, "used_percent": 90}, usage]
                    if used is not None:
                        rows.extend([{**sample, "ts": "2026-11-20T19:55:00Z", "used_percent": used},
                                     {**sample, "ts": "2026-11-20T19:50:00Z", "used_percent": 95}])
                    self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
                    out = self.cli(*command)
                    self.assertEqual("ambiguous provider approval" in out, ambiguous, out)
                    self.assertEqual([row["failure_class"] for row in self.rows("friction")],
                                     ["unapproved-fast-tier"] if denied else [], out)

    def test_run_audits_report_ambiguous_headroom_for_unusable_windows(self):
        self.configure("providers: [{id: pool-a, used_percent: 90}]\n",
                       "  approved_fast: [{target: pool-a, when: {min_headroom: 30}}]\n")
        usage = {"event": "usage", "tier_thread": "worker-a", "source": "t3", "provider": "pool-a",
                 "service_tier": "fast", "tier_observed_at": START, "observed_at": NOW}
        weekly = {"event": "quota-sample", "provider": "pool-a", "window": "weekly",
                  "ts": "2026-11-20T19:55:00Z", "used_percent": 60}
        daily = {**weekly, "window": "daily", "used_percent": 97}
        cases = (
            ("informational", [{**weekly, "used_percent": 99, "informational": True}], False),
            ("legacy collision", [{**weekly, "used_percent": 99}], True),
            ("reset at start", [{**daily, "resets_at": START}], True),
            ("reset before start", [{**daily, "resets_at": "2026-11-20T19:59:00Z"}], True),
            ("fresh after reset", [{**daily, "resets_at": "2026-11-20T19:57:00Z"},
                                   {**daily, "ts": "2026-11-20T19:58:00Z", "used_percent": 60}], False),
            ("older than window", [{**daily, "ts": "2026-11-19T19:55:00Z"}], True),
            ("unknown window older than a day", [{**daily, "window": "custom", "ts": "2026-11-19T19:55:00Z"}], True),
            ("weekly sample older than a day", [{**weekly, "ts": "2026-11-18T20:00:00Z"}], False),
        )
        for label, samples, ambiguous in cases:
            with self.subTest(label=label):
                rows = [weekly, *samples, usage]
                self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
                out = self.cli("history", "--usage")
                self.assertEqual("ambiguous provider approval" in out, ambiguous, out)
                self.assertEqual("run orch.py probe before dispatch" in out, ambiguous, out)
                self.assertEqual(self.rows("friction"), [], out)

    def test_run_audits_do_not_borrow_another_roles_selection(self):
        self.configure("providers: [{id: pool-a}]\n",
                       "  approved_fast: [{target: pool-a, when: {role: [implementer]}}]\n")
        rows = [{"event": "select", "ts": "2026-11-20T20:05:00Z", "repo": "project", "ref": "#42",
                 "provider": "pool-a", "role": "implementer", "complexity": "hard", "risk": "high"},
                {"event": "usage", "tier_thread": "reviewer-x", "ref": "#42", "source": "t3", "provider": "pool-a",
                 "service_tier": "fast", "tier_observed_at": START, "observed_at": NOW}]
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        out = self.cli("history", "--usage")
        self.assertIn("ambiguous provider approval", out)
        self.assertNotIn("switch reviewer-x", out)

    def test_run_audits_prefer_exact_run_to_a_selection_for_the_same_ref(self):
        self.configure("providers: [{id: pool-a}]\n",
                       "  approved_fast: [{target: pool-a, when: {risk: [high]}}]\n")
        source = self.root / "t3.json"
        source.write_text(json.dumps({"threadId": "worker-a", "recentRuns": [
            {"runId": "run-a", "providerInstanceId": "pool-a", "status": "completed",
             "completedAt": NOW, "effectiveServiceTier": "priority"},
        ]}), encoding="utf-8")
        self.snapshot(**{"worker-a": "running"})
        self.cli("usage", "--from", "t3", "--input", str(source))
        with self.ledger.open("a", encoding="utf-8") as ledger:
            select = {"event": "select", "ts": START, "repo": "project", "ref": "#42", "role": "implementer"}
            for run_id, risk in (("run-a", "high"), ("run-b", "low")):
                ledger.write(json.dumps({**select, "run_id": run_id, "risk": risk}) + "\n")
        out = self.cli("history", "--usage")
        self.assertNotIn("ambiguous provider approval", out)
        self.assertNotIn("switch worker-a", out)
        self.assertEqual(self.rows("friction"), [])

    def test_check_reads_codex_config_at_pool_home(self):
        config = self.root / "config.toml"
        config.write_text('service_tier = "priority"\n', encoding="utf-8")
        pools = f"providers:\n  - id: pool-a\n    probe: {{kind: codex, codex_home: {self.root}}}\n"
        self.configure(pools)
        out = self.cli("check")
        self.assertIn("unapproved fast tier", out)
        self.configure(pools, "  approved_fast: [pool-a]\n")
        self.assertNotIn("unapproved fast tier", self.cli("check"))

    def test_expired_default_can_be_restored_before_any_more_dispatches(self):
        config = self.root / "config.toml"
        config.write_text('service_tier = "priority"\n', encoding="utf-8")
        pools = f"providers:\n  - id: pool-a\n    probe: {{kind: codex, codex_home: {self.root}}}\n"
        self.configure(pools, f"  approved_fast: [{{target: pool-a, until: {NOW}}}]\n")
        snapshot = self.root / "empty.threads.json"
        snapshot.write_text('{"repo": "project", "threads": []}', encoding="utf-8")
        for args in (("probe", "--provider", "pool-a"), ("check",), ("tick", str(snapshot))):
            out = self.cli(*args)
            expected = f"action: restore {config} service_tier to default (approval for pool-a expired at "
            self.assertTrue(out.splitlines()[-1].startswith(expected), out)
            self.assertIn("2026-11-20T21:00:00+00:00", out.splitlines()[-1])
        self.assertEqual(config.read_text(encoding="utf-8"), 'service_tier = "priority"\n')
        config.write_text('service_tier = "default"\n', encoding="utf-8")
        self.assertNotIn("action: restore", self.cli("probe", "--provider", "pool-a"))
        self.assertIn("approved_fast: []", self.assets.read_text(encoding="utf-8"))

    def test_claude_speed_and_project_policy(self):
        projects = self.root / "projects"
        projects.mkdir()
        row = {"type": "assistant", "sessionId": "worker-a", "requestId": "request-a",
               "timestamp": START, "message": {"model": "claude-opus-5-5",
                                               "usage": {"input_tokens": 9, "speed": "fast"}}}
        (projects / "session.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")
        self.cli("usage", "--from", "claude", "--sessions", str(projects))
        self.assertEqual(self.rows("usage")[0]["service_tier"], "fast")
        self.snapshot(**{"worker-a": "running"})
        self.assertIn("action: switch worker-a to default", self.cli("history"))
        out = self.cli("history")
        self.assertTrue(out.splitlines()[-1].startswith("ok:"), out)
        self.assertIn("note: 1 past unapproved fast run(s) on 1 thread(s)", out)
        policy = self.root / ".agents"
        policy.mkdir()
        (policy / "orchestration.md").write_text('- Usage: {"flag_unapproved_fast": false}\n', encoding="utf-8")
        self.assertNotIn("past unapproved fast run", self.cli("history", "--usage"))

    def test_history_counts_time_after_approval(self):
        end = "2026-11-20T21:15:00Z"
        self.configure("providers:\n  - id: codex\n",
                       f"  approved_fast: [{{target: codex, until: {NOW}}}]\n")
        source = self.root / "t3.json"
        source.write_text(json.dumps({"thread": {"threadId": "worker-a"}, "recentRuns": [
            {"runId": "run-a", "providerInstanceId": "codex", "status": "completed",
             "startedAt": START, "completedAt": end, "effectiveServiceTier": "priority"}
        ]}), encoding="utf-8")
        self.cli("usage", "--from", "t3", "--input", str(source))
        out = self.cli("history", "--usage")
        self.assertNotIn("switch worker-a", out)
        self.assertIn("note: 1 past unapproved fast run(s) on 1 thread(s)", out)
        self.assertEqual(len(self.rows("friction")), 1)

    def test_history_only_switches_new_active_threads(self):
        source = self.root / "t3.json"
        source.write_text(json.dumps({"threads": [
            {"threadId": f"worker-{tier}", "recentRuns": [{
                "runId": f"run-{tier}", "providerInstanceId": "codex", "status": "completed",
                "completedAt": START, "effectiveServiceTier": tier
            }]} for tier in ("ultrafast", "Priority", "FAST", "STANDARD", "another.tier")
        ]}), encoding="utf-8")
        self.snapshot(**{"worker-ultrafast": "running", "worker-Priority": "running",
                         "worker-FAST": "closed", "worker-STANDARD": "running"})
        self.cli("usage", "--from", "t3", "--input", str(source))
        out = self.cli("history", "--usage")
        self.assertEqual(sum("action:" in line for line in out.splitlines()), 1, out)
        for thread in ("worker-ultrafast", "worker-Priority"):
            self.assertIn(f"note: switch {thread}", out)
        self.assertNotIn("switch worker-STANDARD", out)
        self.assertNotIn("switch worker-FAST", out)
        self.assertIn("2 past unapproved fast run(s) on 2 thread(s)", out)
        out = self.cli("history", "--usage")
        self.assertNotIn("switch worker-", out)
        self.assertIn("4 past unapproved fast run(s) on 4 thread(s)", out)
        self.assertTrue(out.splitlines()[-1].startswith("ok:"), out)

    def test_unknown_tiers_are_not_covered_by_fast_grant(self):
        labels = ("turbo", "ultra_fast", "Ultra-Fast", "max")
        pools = f"providers:\n  - id: pool-a\n    probe: {{kind: codex, codex_home: {self.root}}}\n"
        self.configure(pools, "  approved_fast: [{target: pool-a, tier: fast}]\n")
        config = self.root / "config.toml"
        for tier in labels:
            config.write_text(f'service_tier = "{tier}"\n')
            self.assertIn("unapproved fast tier", self.cli("check"), tier)
        config.unlink()
        source = self.root / "t3.json"
        source.write_text(json.dumps({"threads": [
            {"threadId": f"worker-{tier}", "recentRuns": [{
                "runId": f"run-{tier}", "providerInstanceId": "pool-a", "status": "completed",
                "completedAt": START, "effectiveServiceTier": tier
            }]} for tier in (*labels, "fast", "Priority")
        ]}))
        self.cli("usage", "--from", "t3", "--input", str(source))
        self.cli("history", "--usage")
        self.assertEqual(len(self.rows("friction")), len(labels))

    def test_fast_profile_warns_before_expiry(self):
        config = self.root / "config.toml"
        pool = f"providers:\n  - id: pool-a\n    probe: {{kind: codex, codex_home: {self.root}}}\n"
        profile = 'profile = "worker"\nservice_tier = "STANDARD"\n[profiles.worker]\nservice_tier = "UltraFast"\n'
        config.write_text(profile, encoding="utf-8")
        self.configure(pool, "  approved_fast: [pool-a]\n")
        self.assertIn("profiles.worker.service_tier to default", self.cli("check").splitlines()[-1])
        self.configure(pool, "  approved_fast: [{target: pool-a, tier: ultrafast, until: 2026-11-20T22:00:00Z}]\n")
        snapshot = self.snapshot()
        for args in (("check",), ("probe", "--provider", "pool-a"), ("tick", str(snapshot))):
            out = self.cli(*args)
            self.assertIn(f"note: {config} sets UltraFast globally; approval pool-a expires ", out)
            self.assertNotIn("action: restore", out)
        self.configure(pool, f"  approved_fast: [{{target: pool-a, until: {NOW}}}]\n")
        self.assertIn("profiles.worker.service_tier to default", self.cli("check").splitlines()[-1])
        self.assertEqual(config.read_text(encoding="utf-8"), profile)

    def test_pool_policy_agrees_across_select_and_audits(self):
        config = self.root / "config.toml"
        config.write_text('service_tier = "priority"\n', encoding="utf-8")
        source = self.root / "t3.json"
        source.write_text(json.dumps({"threadId": "worker-a", "recentRuns": [
            {"runId": "run-a", "providerInstanceId": "pool-a", "status": "completed",
             "completedAt": NOW, "effectiveServiceTier": "priority"},
        ]}), encoding="utf-8")
        snapshot = self.snapshot(**{"worker-a": "running"})
        for policy, approval, permitted in (
            ("fast", "", True),
            ("fast-when-approved", "", False),
            ("fast-when-approved", f"  approved_fast: [{{target: pool-a, until: {NOW}}}]\n", False),
        ):
            with self.subTest(policy=policy, approval=approval):
                pools = f"""providers:
  - id: pool-a
    service_tier: {policy}
    probe: {{kind: codex, codex_home: {self.root}}}
"""
                self.configure(pools, approval)
                self.ledger.unlink(missing_ok=True)
                out = self.cli("select", "--complexity", "standard", "--risk", "low",
                               "--available", "pool-a:gpt-6-2-sol")
                self.assertIn("service_tier=fast" if permitted else "service_tier=default", out.splitlines()[-1])
                self.assertEqual("action: restore" not in self.cli("check"), permitted)
                for audit in (("history", "--usage"), ("tick", str(snapshot))):
                    self.ledger.unlink(missing_ok=True)
                    self.cli("usage", "--from", "t3", "--input", str(source))
                    self.assertEqual("switch worker-a" not in self.cli(*audit), permitted)
                    self.assertEqual(not self.rows("friction"), permitted)

    def test_t3_unknown_pool_uses_driver_or_catalog_model_family(self):
        source = self.root / "t3.json"
        source.write_text(json.dumps({"threads": [
            {"threadId": thread, "recentRuns": [{
                "runId": f"run-{thread}", "providerInstanceId": "opaque-instance", "status": "completed",
                "completedAt": NOW, "effectiveServiceTier": tier, **evidence
            }]} for thread, tier, evidence in (
                ("driver-worker", "FLEX", {"driverKind": "codex"}),
                ("model-worker", "flex", {"executedModel": "gpt-6.2-sol"}),
                ("fast-worker", "ultrafast", {"executedModel": "gpt-6.2-sol"}),
            )
        ]}), encoding="utf-8")
        self.snapshot(**{f"{name}-worker": "running" for name in ("driver", "model", "fast")})
        self.cli("usage", "--from", "t3", "--input", str(source))
        out = self.cli("history", "--usage")
        self.assertIn("switch fast-worker to default", out)
        self.assertNotIn("switch driver-worker", out)
        self.assertNotIn("switch model-worker", out)
        self.assertEqual(len(self.rows("friction")), 1)

    def test_t3_unknown_pool_prefers_driver_quirk_to_model_family(self):
        (self.root / "catalog.local.yaml").write_text(
            "quirks:\n  codex: {standard_service_tiers: [default, driver-tier]}\n"
            "  openai: {standard_service_tiers: [default, family-tier]}\n", encoding="utf-8")
        source = self.root / "t3.json"
        source.write_text(json.dumps({"threads": [
            {"threadId": thread, "recentRuns": [{
                "runId": f"run-{thread}", "providerInstanceId": "opaque-instance", "status": "completed",
                "completedAt": NOW, "effectiveServiceTier": tier,
                "driverKind": "codex", "executedModel": "gpt-6.2-sol",
            }]} for thread, tier in (("driver-worker", "driver-tier"), ("family-worker", "family-tier"))
        ]}), encoding="utf-8")
        self.snapshot(**{"driver-worker": "running", "family-worker": "running"})
        self.cli("usage", "--from", "t3", "--input", str(source))
        out = self.cli("history", "--usage")
        self.assertIn("switch family-worker to default", out)
        self.assertNotIn("switch driver-worker", out)

    def test_claude_select_and_launch_use_standing_fast_policy(self):
        self.configure("providers: [{id: claudeAgent, service_tier: fast}]\n")
        self.assertIn("service_tier=fast", self.cli("select", "--complexity", "standard", "--risk", "low",
                                                     "--available", "claudeAgent:claude-opus-5-5"))
        (self.root / "brief.md").write_text("GOAL: Review the example.\n", encoding="utf-8")
        spec = self.root / "worker.launch.yaml"
        spec.write_text("""version: 1
role: implementer
title: example
brief: brief.md
rubric: {size: 0, uncertainty: 0, deps: 0, consequences: 0, verification: 0, coordination: 0}
available: [claudeAgent:claude-opus-5-5]
""", encoding="utf-8")
        self.cli("launch", str(spec), "--no-probe")
        payload = json.loads((self.root / "worker.payload.json").read_text(encoding="utf-8"))
        self.assertIn({"id": "fastMode", "value": True}, payload["modelSelection"]["options"])

    def test_launch_and_select_apply_the_same_conditional_grants(self):
        (self.root / "brief.md").write_text("GOAL: Review the example.\n", encoding="utf-8")
        spec = self.root / "worker.launch.yaml"
        available = "claudeAgent:claude-opus-5-5"
        cases = (
            ("implementer", "implementer", "low", None),
            ("implementer", "implementer", "high", "risk low not in [high]"),
            ("reviewer", "reviewer", "low", None),
            ("reviewer", "implementer", "low", "role reviewer not in [implementer]"),
            ("orchestrator", "orchestrator", "low", None),
        )
        for role, grant_role, risk, skipped in cases:
            with self.subTest(role=role, grant_role=grant_role, risk=risk):
                self.configure("providers: [{id: claudeAgent, service_tier: fast-when-approved}]\n",
                               "  approved_fast:\n    - target: claudeAgent\n"
                               f"      when: {{role: [{grant_role}], complexity: [standard], risk: [{risk}]}}\n")
                implementer = "codex:gpt-6.2-sol"
                role_spec = f"implementer: {implementer}\n" if role == "reviewer" else ""
                spec.write_text(f"version: 1\nrole: {role}\nbrief: brief.md\n{role_spec}"
                                "rubric: {size: 2, uncertainty: 0, deps: 0, consequences: 0, verification: 0, coordination: 0}\n"
                                f"available: [{available}]\n", encoding="utf-8")
                role_args = {"reviewer": ("--implementer", implementer), "orchestrator": ("--coordination", "0")}
                selected = self.cli("select", "--role", role, "--complexity", "standard", "--risk", "low",
                                    "--available", available, *role_args.get(role, ()))
                launched = self.cli("launch", str(spec), "--no-probe")
                request = next(line.removeprefix("requested: ") for line in launched.splitlines()
                               if line.startswith("requested: "))
                candidate, tier = request.split(" ", 1)
                provider, model_effort = candidate.split(":")
                model, effort = model_effort.split("@")
                self.assertIn(f"{provider}/{model} @ {effort} {tier}", selected.splitlines()[-1])
                self.assertIn("service_tier=fast" if skipped is None else "service_tier=default", request)
                expected = [f"note: grant for claudeAgent skipped: {skipped}"] if skipped else []
                for output in (selected, launched):
                    self.assertEqual([line for line in output.splitlines() if line.startswith("note: grant ")],
                                     expected, output)

    def test_orchestrator_select_reports_a_missing_grant_context_field(self):
        self.configure("providers: [{id: claudeAgent, service_tier: fast-when-approved}]\n",
                       "  approved_fast: [{target: claudeAgent, when: {complexity: [standard], risk: [low]}}]\n")
        base = ("--role", "orchestrator", "--coordination", "0", "--available", "claudeAgent:claude-opus-5-5")
        for missing, supplied, accepted in (("complexity", ("--risk", "low"), "standard"),
                                             ("risk", ("--complexity", "standard"), "low")):
            with self.subTest(missing=missing):
                out = self.cli("select", *base, *supplied)
                self.assertIn(f"note: grant for claudeAgent skipped: {missing} unknown not in [{accepted}]", out)
                self.assertIn("service_tier=default", out.splitlines()[-1])
