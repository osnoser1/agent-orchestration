"""Regressions for failure capture, early handbacks, context and plan routing."""
import json
import os
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from tests._isolation import isolate_module as setUpModule, run_cli  # noqa: E402
from tests.test_retro_stack import ORCH, RetroWorkspace  # noqa: E402


class OrchestrationRegressionTests(RetroWorkspace):
    def test_refusal_policy_is_identical_for_structured_and_free_text(self):
        self.assets.write_text("preferences: {refusal: {patterns: {pool-a: [local_block]}, "
                               "text_patterns: {'*': [Local safety stop]}}}\n")
        cases = (
            ("claudeAgent", "stop_reason: refusal"),
            ("codex", "finish_reason: content_filter"),
            ("antigravity", "blockReason: IMAGE_SAFETY"),
            ("pool-a", "Potentially unintended activity"),
            ("pool-a", "Local safety stop"),
            ("pool-a", "code: local_block"),
            ("pool-a", "code: content_policy_violation"),
        )
        for provider, message in cases:
            with self.subTest(provider=provider, message=message):
                args = ("failure", message, "--ref", message, "--provider", provider, "--known", ".*=>rerun")
                rc, out = self.orch(*args, "--run-id", "first")
                self.assertEqual(rc, 0, out)
                self.assertIn("--failure-class refusal", out)
                self.assertIn("retry on the same provider instance in the same thread: reword the brief", out)
                self.assertEqual(self.rows()[-1]["category"], "refusal")
                self.assertEqual(self.rows()[-1]["provider"], provider)
                self.assertEqual(self.rows()[-1]["error_excerpt"], message)
                self.assertIn("next: retry", self.rows()[-1]["note"])
                for run in ("second", "first"):
                    rc, out = self.orch(*args, "--run-id", run)
                    self.assertEqual(rc, 0, out)
                    self.assertIn(f"action: run orch.py select --role reviewer --exclude-provider {provider} ", out)
                self.assertIn("next: switch", self.rows()[-1]["note"])

    def test_refusal_switches_after_retries_and_stops_at_the_family_limit(self):
        base = ("--ref", "deploy", "--role", "implementer", "--known", ".*=>rerun")
        rc, out = self.orch("failure", "stop_reason: refusal", *base, "--provider", "claudeAgent", "--run-id", "a1",
                            "--long-running")
        self.assertEqual(rc, 0, out)
        self.assertIn("in a fresh child with a short brief, not in the blocked thread: reword the brief", out)
        rc, out = self.orch("failure", "Potentially unintended activity", *base, "--provider", "claudeAgent", "--run-id", "a2")
        self.assertIn("action: run orch.py select --role implementer --exclude-provider claudeAgent and dispatch its "
                      "candidate in the same thread with the same accurate brief", out)
        rc, out = self.orch("failure", "finish_reason: content_filter", *base, "--provider", "codex", "--run-id", "b1", "--full")
        self.assertEqual(rc, 0, out)
        self.assertIn("families refused: 2/2", out)
        self.assertTrue(out.endswith("do not switch providers again\n"), out)
        rows = [row for row in self.rows() if row.get("category") == "refusal"]
        self.assertEqual([(r["provider"], r.get("family"), r["note"].rsplit(" ", 1)[-1]) for r in rows],
                         [("claudeAgent", "anthropic", "retry"), ("claudeAgent", "anthropic", "switch"),
                          ("codex", "openai", "stop")])
        self.assertTrue(all(r["error_excerpt"] for r in rows))

    def test_refusal_policy_keys(self):
        self.assets.write_text("preferences: {refusal: {retries: 0, reword_first: false, max_families: 3}}\n")
        base = ("--ref", "item", "--known", ".*=>rerun")
        out = self.orch("failure", "code: content_policy_violation", *base, "--provider", "pool-a", "--run-id", "a")[1]
        self.assertIn("--exclude-provider pool-a", out)
        out = self.orch("failure", "code: content_policy_violation", *base, "--provider", "pool-b", "--run-id", "b")[1]
        self.assertIn("--exclude-provider pool-a --exclude-provider pool-b", out)
        out = self.orch("failure", "code: content_policy_violation", *base, "--provider", "pool-c", "--run-id", "c")[1]
        self.assertIn("report the refusals from 3 families", out)
        self.assets.write_text("preferences: {refusal: {reword_first: false, max_families: 1}}\n")
        base = ("--ref", "other", "--known", ".*=>rerun", "--provider", "pool-a")
        self.assertIn(": repeat the same brief;", self.orch("failure", "code: content_policy_violation", *base, "--run-id", "a")[1])
        self.assertIn("report the refusals from 1 families", self.orch("failure", "code: content_policy_violation", *base, "--run-id", "b")[1])

    def test_failure_excerpt_redaction_and_friction_categories(self):
        message = "\n  \nConnection refused at /private/checkout.py with Bearer fake-value\nextra line"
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
        rc, out = self.orch(*opts, "--category", "INSTRUCTION")
        self.assertEqual(rc, 1, out)
        self.assertIn("action: rerun log with --category agents-md", out)
        self.assertEqual(self.orch(*opts, "--category", "Instructions")[0], 0)
        self.assertEqual(self.rows()[-1]["category"], "agents-md")
        self.assertNotIn("unknown:", self.orch("retro-check", "--repo", "sample")[1])
        self.assertEqual(self.orch(*opts, "--category", "unknown")[0], 0)
        rc, out = self.orch("retro-check", "--repo", "sample")
        self.assertEqual(rc, 0, out)
        self.assertIn("unknown: 1/2 (50%)", out)
        self.assertTrue(out.splitlines()[-1].startswith("ok: no retro"), out)
        self.assertEqual(self.orch(*opts, "--category", "Unknown")[0], 0)
        out = self.orch("retro-check", "--repo", "sample")[1]
        self.assertIn("classify unknown friction when grouping evidence for filing", out)
        repo = self.rows()[0]["repo"]
        full = self.orch("retro-check", "--repo", repo, "--full")[1]
        self.assertIn("Dispatch or worker failure (infra) — Connection refused", full)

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
        rc, out = self.orch(*complete, "--run-id", "run-one")
        self.assertEqual(rc, 0, out)
        self.assertIn("use a new --run-id for a different turn", out)
        self.assertEqual(len(self.rows()), 1)
        escalate = ("escalate", "--role", "implementer", "--cause", "status", "--ref", "task",
                    "--current", f"pool-a:claude-sonnet-5-5@{current}", "--complexity", "standard", "--risk", "low")
        out = self.orch(*escalate, *available)[1]
        self.assertIn("action: continue", out)
        self.assertIn("log the continued turn with a new --run-id", out)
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

    def test_final_completion_after_handback_has_no_duplicate_warning(self):
        selected = ("log", "--ref", "task", "--role", "implementer")
        self.assertEqual(self.orch(*selected, "--event", "select", "--complexity", "standard",
                                   "--risk", "low", "--provider", "pool-a", "--model", "engine",
                                   "--effort", "medium", "--effective", "pool-a:engine@medium")[0], 0)
        completed = (*selected, "--event", "complete")
        self.assertEqual(self.orch(*completed, "--outcome", "incomplete", "--run-id", "first")[0], 0)
        rc, out = self.orch(*completed, "--outcome", "ok")
        self.assertEqual(rc, 0, out)
        self.assertNotIn("already has a complete for this attempt", out)
        self.assertIn("already has a complete for this attempt", self.orch(*completed, "--outcome", "ok")[1])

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
