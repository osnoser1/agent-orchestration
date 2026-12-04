"""Regressions for failure capture, early handbacks, context and plan routing."""
import json
import os

from tests.test_retro_stack import ORCH, RetroWorkspace, run_cli
from tests._isolation import isolate_module as setUpModule


class OrchestrationRegressionTests(RetroWorkspace):
    def test_safety_text_is_recorded_and_stops_automatic_dispatch(self):
        self.assets.write_text("preferences: {refusal: {text_patterns: {'*': [Local safety stop]}}}\n")
        for message in ("Potentially unintended activity", "Local safety stop", "code: content_policy_violation"):
            rc, out = self.orch("failure", message, "--ref", message, "--provider", "pool-a")
            self.assertEqual(rc, 0, out)
            self.assertIn("--failure-class refusal", out)
            self.assertIn("action: stop this task", out)
            self.assertEqual(self.rows()[-1]["category"], "refusal")
            self.assertEqual(self.rows()[-1]["error_excerpt"], message)

    def test_failure_excerpt_redaction_and_friction_categories(self):
        message = "Connection refused at /private/checkout.py with Bearer fake-value\nextra line"
        rc, out = self.orch("failure", message, "--ref", "task")
        self.assertEqual(rc, 0, out)
        row = self.rows()[-1]
        self.assertIn("<path>", row["error_excerpt"])
        for private in ("private", "checkout.py", "fake-value", "extra line"):
            self.assertNotIn(private, row["error_excerpt"])
        rc, out = self.orch("failure", "runner vanished", "--known", "vanished=>rerun", "--ref", "infra")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.rows()[-1]["category"], "no-ops")
        self.assertEqual(self.orch("failure", "tool call failed " + "word " * 40, "--ref", "tool")[0], 0)
        self.assertEqual(self.rows()[-1]["category"], "tool-economy")
        self.assertEqual(len(self.rows()[-1]["error_excerpt"]), 160)
        opts = ("log", "--event", "friction", "--repo", "sample", "--ref", "task", "--note", "example")
        rc, out = self.orch(*opts, "--category", "tool-econmy")
        self.assertEqual(rc, 1, out)
        self.assertIn("action: rerun log with --category tool-economy", out)
        self.assertEqual(self.orch(*opts, "--category", "instructions")[0], 0)
        self.assertEqual(self.rows()[-1]["category"], "agents-md")
        self.assertEqual(self.orch(*opts, "--category", "unknown")[0], 0)
        rc, out = self.orch("retro-check", "--repo", "sample")
        self.assertEqual(rc, 0, out)
        self.assertIn("unknown: 1/2 (50%)", out)
        self.assertIn("reclassify unknown friction before filing", out)

    def test_rank_uses_distinct_recent_runs_and_exact_pool(self):
        self.assets.write_text("providers: [{id: pool-a, policy: spend-first}, {id: pool-b, policy: preserve}]\n")
        select = ("select", "--role", "implementer", "--complexity", "standard", "--risk", "low")
        available = ("--available", "pool-a:claude-sonnet-5-5,pool-b:claude-sonnet-5-5")
        first = self.orch(*select, *available)[1].splitlines()[-1]
        self.assertIn("dispatch pool-a", first)
        current = first.partition(" @ ")[2].split()[0]
        complete = ("log", "--event", "complete", "--outcome", "incomplete", "--repo", self.root.name,
                    "--ref", "task", "--role", "implementer",
                    "--effective", f"pool-a:claude-sonnet-5-5@{current}")
        self.assertEqual(self.orch(*complete, "--run-id", "run-one")[0], 0)
        self.assertEqual(self.orch(*complete, "--run-id", "run-one")[0], 0)
        self.assertEqual(len(self.rows()), 1)
        escalate = ("escalate", "--role", "implementer", "--cause", "status", "--ref", "task",
                    "--current", f"pool-a:claude-sonnet-5-5@{current}", "--complexity", "standard", "--risk", "low")
        self.assertIn("action: continue", self.orch(*escalate, *available)[1])
        self.assertEqual(self.orch(*complete, "--run-id", "run-two")[0], 0)
        self.assertIn("rerun select --role implementer", self.orch(*escalate, *available)[1])
        out = self.orch(*select, *available)[1]
        self.assertIn("2 early handbacks in 24h", out)
        self.assertIn("dispatch pool-b", out)
        self.assertIn("dispatch pool-a", self.orch(*select, "--available", "pool-a:claude-sonnet-5-5")[1])
        self.assertNotIn("demoted", self.orch(*select, *available, now="2026-11-22T00:00:00Z")[1])
        config = self.assets.read_text()
        for settings in ("early_handback_limit: 0", "early_handback_limit: 3", "early_handback_window_hours: 1"):
            self.assets.write_text(config + f"preferences: {{select: {{{settings}}}}}\n")
            self.assertNotIn("demoted", self.orch(*select, *available, now="2026-11-20T23:00:00Z")[1])

    def test_context_default_percent_and_explicit_disable(self):
        args = ("policy", "--context-window", "100003", "--context-tokens")
        self.assertIn("keep context", self.orch(*args, 75002)[1])
        self.assertIn("refresh context", self.orch(*args, 75003)[1])
        self.assets.write_text("preferences: {context: {refresh_tokens: null}}\n")
        self.assertIn("disabled", self.orch(*args, 99999)[1])
        self.assets.write_text("preferences: {context: {refresh_percent: 80}}\n")
        self.assertIn("keep context", self.orch(*args, 75003)[1])
        (self.root / ".agents").mkdir()
        (self.root / ".agents/orchestration.md").write_text('- Context: {"refresh_percent": 60}\n')
        self.assertIn("refresh context", self.orch(*args, 75003)[1])

    def test_owner_guidance_after_mutation_uses_explicit_owner(self):
        plan = self.root / "plan.md"
        plan.write_text("## Current state\n- Thread: worker\n")
        args = ("item", plan, "example", "--state", "pending")
        rc, out = self.orch(*args, "--new", "--owner-thread", "actual-owner")
        self.assertEqual(rc, 0, out)
        self.assertIn("action: add Owner thread: actual-owner", out)
        rc, out = self.orch(*args, "--json")
        self.assertEqual(rc, 0, out)
        self.assertIn("add Owner thread:", json.loads(out)["decision"])
        plan.write_text(plan.read_text().replace("## Current state\n", "## Current state\n- Owner thread: <owning-thread-id>\n"))
        self.assertIn("action: add Owner thread: actual-owner", self.orch(*args, "--owner-thread", "actual-owner")[1])
        plan.write_text(plan.read_text().replace("<owning-thread-id>", "actual-owner"))
        self.assertNotIn("add Owner thread:", self.orch(*args)[1])

    def test_owner_guidance_can_use_the_current_harness_thread(self):
        plan = self.root / "plan.md"
        plan.write_text("## Current state\n")
        env = {**os.environ, "T3CODE_THREAD_ID": "t3-owner", "CODEX_THREAD_ID": "codex-session"}
        result = run_cli(ORCH, "--harness", "t3", "item", str(plan), "example", "--new",
                         "--assets", str(self.assets), cwd=self.root, env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("action: add Owner thread: t3-owner", result.stdout)
