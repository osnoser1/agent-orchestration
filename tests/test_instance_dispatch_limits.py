"""Exercise instance limits through selection, deferral, validation, and failure recovery."""

import json
import os
import shlex
import subprocess
import tempfile
import unittest
from pathlib import Path

from tests._isolation import isolate_module, run_orch
from tests._orch_test_support import ORCH, orch

setUpModule = isolate_module

NOW = "2026-11-20T21:00:00Z"


class InstanceDispatchLimits(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.root = root
        self.assets, self.ledger = root / "assets.yaml", root / "ledger.jsonl"
        self.assets.write_text("providers:\n  - id: pool-a\n    policy: spend-first\n    max_concurrent: 1\n"
                               "  - id: pool-b\n", encoding="utf-8")

    def receipt(self, event, ref="busy", *, provider="pool-a", repo="demo", role="implementer",
                stamp=NOW, omit=(), **fields):
        row = dict(ts=stamp, event=event, repo=repo, ref=ref, role=role, provider=provider, **fields)
        with self.ledger.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({key: value for key, value in row.items() if key not in omit}) + "\n")

    def command(self, command, *flags, harness="unscoped"):
        argv = [*(("--harness", harness) if harness != "unscoped" else ()), command, *flags, "--assets", str(self.assets), "--now", NOW]
        return run_orch(orch, ORCH, argv, self.root, {key: os.environ[key] for key in ("HOME", "PATH")})

    def select(self, command, *flags, available="pool-a:gpt-6-2-sol", harness="unscoped"):
        return self.command(command, "--ref", "next", "--complexity", "standard", "--risk", "medium",
                            "--available", available, *flags, harness=harness)

    def test_busy_instance_queues_and_completion_frees_it(self):
        self.receipt("select")
        self.receipt("complete", repo="other")
        self.receipt("complete", role="reviewer")
        for command in ("select", "defer"):
            rc, output = self.select(command)
            self.assertEqual(rc, 0, output)
            self.assertIn("queue next for the next batch (instance pool-a at cap 1/1)", output)
            self.assertIn("--repo demo --ref busy --role implementer --outcome failed", output)
        self.receipt("complete", outcome="ok")
        for command, expected in (("select", 0), ("defer", 5)):
            rc, output = self.select(command)
            self.assertEqual(rc, expected, output)
            self.assertIn("dispatch pool-a/", output)

    def test_case_variant_cannot_bypass_cap_in_either_view(self):
        self.receipt("select")
        for harness in ("unscoped", "t3"):
            with self.subTest(harness=harness):
                rc, output = self.select("select", available="POOL-A:gpt-6-2-sol", harness=harness)
                self.assertEqual(rc, 0, output)
                self.assertIn("instance pool-a at cap 1/1", output)
                self.assertNotIn("dispatch POOL-A/", output)

    def test_manual_reset_is_offered_at_capacity(self):
        config = self.assets.read_text(encoding="utf-8")
        exhausted = config.replace("    max_concurrent: 1", "    max_concurrent: 1\n    manual_reset: true\n"
                                   "    status: exhausted\n    exhausted_until: 2026-11-25T21:00:00Z")
        self.assets.write_text(exhausted, encoding="utf-8")
        self.receipt("select")

        rc, output = self.select("select")
        self.assertEqual(rc, 3, output)
        self.assertIn("action: ask the user once to apply the manual reset for pool-a", output)

        rc, output = self.command("status", "pool-a", "ok")
        self.assertEqual(rc, 0, output)
        rc, output = self.select("select")
        self.assertEqual(rc, 0, output)
        self.assertIn("queue next for the next batch (instance pool-a at cap 1/1)", output)

    def test_equivalent_alternative_respects_pool_caps(self):
        self.receipt("select")
        available = "pool-a:gpt-6-2-sol,pool-b:gpt-6-2-sol"
        for command, expected in (("select", 0), ("defer", 5)):
            rc, output = self.select(command, available=available)
            self.assertEqual(rc, expected, output)
            self.assertIn("dispatch pool-b/", output)
        rc, output = self.select("defer", "--pool-busy", "pool-b=2", available=available)
        self.assertEqual(rc, 0, output)
        self.assertIn("instance pool-a at cap 1/1", output)

    def test_ignored_phase_option_cannot_bypass_instance_cap(self):
        self.receipt("select")
        rc, output = self.select("select", "--phase", "plan")
        self.assertEqual(rc, 0, output)
        self.assertIn("instance pool-a at cap 1/1", output)

    def test_existing_orchestrator_can_change_effort_in_place_at_cap(self):
        original = self.assets.read_text(encoding="utf-8")
        self.assets.write_text("preferences:\n  orchestrator:\n    phase_effort: on\n" + original, encoding="utf-8")
        self.receipt("select", role="orchestrator")
        rc, output = self.command("select", "--role", "orchestrator", "--coordination", "0",
                                  "--phase", "plan", "--current", "pool-a:gpt-6-2-sol@high",
                                  "--available", "pool-a:gpt-6-2-sol")
        self.assertEqual(rc, 0, output)
        self.assertIn("action: stay on pool-a/gpt-6-2-sol @ high", output)

    def test_expired_and_future_receipts_leave_capacity(self):
        self.receipt("select", "expired", stamp="2026-11-19T21:00:00Z")
        self.receipt("select", "future", stamp="2026-11-20T21:01:00Z")
        rc, output = self.select("select")
        self.assertEqual(rc, 0, output)
        self.assertIn("dispatch pool-a/", output)

    def test_zero_instance_cap_is_rejected(self):
        self.assets.write_text("providers:\n  - id: pool-a\n    max_concurrent: 0\n", encoding="utf-8")
        rc, output = self.command("check")
        self.assertNotEqual(rc, 0, output)
        self.assertIn("max_concurrent", output)

    def log_select(self, ref="next", provider="pool-a", role="implementer", harness="unscoped", repo=None):
        rc, output = self.command("log", "--event", "select", "--complexity", "standard", "--risk", "medium",
                                  "--ref", ref, "--provider", provider, "--model", "gpt-6-2-sol", "--effort", "high",
                                  "--role", role, *(("--repo", repo) if repo else ()), harness=harness)
        self.assertEqual(rc, 0, output)

    def test_wake_reselection_does_not_count_its_own_slot(self):
        self.log_select()
        for command, expected in (("select", 0), ("defer", 5)):
            rc, output = self.select(command)
            self.assertEqual(rc, expected, output)
            self.assertIn("dispatch pool-a/", output)
        self.receipt("select", "next", repo="other")
        rc, output = self.select("select")
        self.assertEqual(rc, 0, output)
        self.assertIn("instance pool-a at cap 1/1", output)
        self.assertIn("--repo other --ref next --role implementer", output)

    def test_exhaust_can_recover_before_logging_completion(self):
        for role in ("implementer", "orchestrator"):
            with self.subTest(role=role):
                self.ledger.unlink(missing_ok=True)
                self.log_select(role=role)
                flags = ("--self", "--coordination", "0") if role == "orchestrator" else (
                    "--complexity", "standard", "--risk", "medium")
                rc, output = self.command("exhaust", "pool-b", "Try again in 2 hours", *flags,
                                          "--ref", "next", "--available", "pool-a:gpt-6-2-sol")
                self.assertEqual(rc, 0, output)
                recovery = "switch this conversation to pool-a/" if role == "orchestrator" else "dispatch pool-a/"
                self.assertIn(recovery, output)

    def test_cap_above_one_counts_distinct_refs_and_legacy_role(self):
        self.assets.write_text(self.assets.read_text().replace("max_concurrent: 1", "max_concurrent: 2"))
        self.receipt("select", "missing-repo", omit=("repo",))
        self.receipt("select", "a", omit=("role",))
        _, output = self.select("select")
        self.assertIn("dispatch pool-a/", output)
        self.receipt("select", "b")
        _, output = self.select("select")
        self.assertIn("instance pool-a at cap 2/2", output)
        self.assertIn("--ref a --role implementer", output)
        self.assertIn("--ref b --role implementer", output)

    def test_cap_does_not_discard_unmet_preference_for_a_free_dispatch(self):
        available = "pool-a:gpt-6-2-sol,pool-b:claude-sonnet-5-5"
        _, free = self.select("select", "--prefer-family", "openai", available=available)
        self.assertIn("dispatch pool-a/", free)
        _, other = self.select("select", "--prefer-family", "openai", available="pool-b:claude-sonnet-5-5")
        self.assertIn("dispatch pool-b/", other)
        self.receipt("select")
        _, output = self.select("select", "--prefer-family", "openai", available=available)
        self.assertIn("instance pool-a at cap 1/1", output)

    def test_harness_aliases_are_canonical_in_new_receipts(self):
        self.assets.write_text(
            "providers:\n"
            "  - id: pool-a\n    max_concurrent: 1\n    aliases: {first: [default]}\n"
            "  - id: pool-b\n    max_concurrent: 1\n    aliases: {second: [default]}\n",
            encoding="utf-8",
        )
        self.log_select(ref="busy", provider="default", harness="first")
        row = json.loads(self.ledger.read_text().splitlines()[-1])
        self.assertEqual(row["provider_instance"], "pool-a")
        _, first = self.select("select", available="default:gpt-6-2-sol", harness="first")
        self.assertIn("instance pool-a at cap 1/1", first)
        _, second = self.select("select", available="default:gpt-6-2-sol", harness="second")
        self.assertIn("dispatch default/", second)
        _, canonical = self.select("select")
        self.assertIn("instance pool-a at cap 1/1", canonical)

    def test_ambiguous_historical_alias_warns_once_and_dispatches(self):
        self.assets.write_text(
            "providers:\n"
            "  - id: pool-a\n    max_concurrent: 1\n    aliases: {first: [default]}\n"
            "  - id: pool-b\n    aliases: {second: [default]}\n"
            "  - id: pool-c\n",
            encoding="utf-8",
        )
        self.receipt("select", provider="default")
        for command, expected in (("select", 0), ("defer", 5)):
            rc, output = self.select(command, available="pool-c:gpt-6-2-sol")
            self.assertEqual(rc, expected, output)
            self.assertIn("dispatch pool-c/", output)
            self.assertEqual(output.count("warning: instance capacity"), 1, output)
        rc, output = self.command("exhaust", "pool-b", "Try again in 2 hours", "--ref", "next",
                                  "--complexity", "standard", "--risk", "medium", "--available", "pool-c:gpt-6-2-sol")
        self.assertEqual(rc, 0, output)
        self.assertIn("dispatch pool-c/", output)
        self.assertEqual(output.count("warning: instance capacity"), 1, output)

    def test_filter_preserves_cross_family_discovery_for_same_family_reviewer(self):
        with self.assets.open("a", encoding="utf-8") as assets:
            assets.write("  - id: cross\n    max_concurrent: 1\n    status: exhausted\n"
                         "    exhausted_until: 2026-11-22T21:00:00Z\n")
        self.receipt("select", role="reviewer")
        self.receipt("select", "cross-work", provider="cross", role="reviewer")
        catalog = Path(__file__).parent / "fixtures/behaviour/inputs/catalog.yaml"
        rc, output = self.select("select", "--risk", "high", "--implementer", "engine-a", "--full",
                                 "--catalog", str(catalog),
                                 available="pool-a:engine-z,pool-b:engine-z,cross:engine-b")
        self.assertEqual(rc, 0, output)
        self.assertIn("dispatch reviewer pool-b/", output)
        self.assertIn("degraded", output)
        self.assertIn("followup recorded: [preferred-review] next", output)

    def test_user_hold_releases_slot_and_wake_records_new_selection(self):
        self.log_select(ref="held", role="reviewer")
        rc, output = self.select("select")
        self.assertEqual(rc, 0, output)
        self.assertIn("--ref held --role reviewer", output)
        rc, output = self.command("defer", "--user-hold", "--ref", "held", "--role", "reviewer", "--needs", "T2")
        self.assertEqual(rc, 0, output)
        self.assertIn("hold held as the user asked", output)
        _, output = self.select("select")
        self.assertIn("dispatch pool-a/", output)
        self.log_select(ref="held", role="reviewer")
        _, output = self.select("select")
        self.assertIn("--ref held --role reviewer", output)

    def test_failure_hint_uses_role_for_instance_completion(self):
        rc, output = self.command("failure", "socket hang up", "--ref", "next", "--role", "reviewer")
        self.assertEqual(rc, 0, output)
        self.assertIn(f"--failure-class infra --ref next --role reviewer --repo {self.root.name}", output)


    def test_cross_checkout_reselection_and_hold_use_explicit_repo(self):
        self.log_select(repo="actual-app")
        for command, expected in (("select", 0), ("defer", 5)):
            rc, output = self.select(command, "--repo", "actual-app")
            self.assertEqual(rc, expected, output)
            self.assertIn("dispatch pool-a/", output)
        rc, output = self.command("exhaust", "pool-b", "Try again in 2 hours", "--ref", "next",
                                  "--repo", "actual-app", "--complexity", "standard", "--risk", "medium",
                                  "--available", "pool-a:gpt-6-2-sol")
        self.assertEqual(rc, 0, output)
        self.assertIn("dispatch pool-a/", output)
        rc, output = self.command("defer", "--user-hold", "--ref", "next", "--needs", "T2", "--repo", "actual-app")
        self.assertEqual(rc, 0, output)
        holds = [row for line in self.ledger.read_text().splitlines() if (row := json.loads(line))["event"] == "instance-hold"]
        self.assertEqual([row["repo"] for row in holds], ["actual-app"])
        _, output = self.select("select")
        self.assertIn("dispatch pool-a/", output)

    def test_worktree_launch_and_select_share_the_remote_repo_identity(self):
        git = ["git", "-C", str(self.root)]
        subprocess.run([*git, "init", "-q"], check=True)
        subprocess.run([*git, "remote", "add", "origin", "https://example.invalid/team/actual-app.git"], check=True)
        subprocess.run([*git, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                        "commit", "-q", "--allow-empty", "-m", "initial"], check=True)
        subprocess.run([*git, "update-ref", "refs/remotes/origin/main", "HEAD"], check=True)
        subprocess.run([*git, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main"], check=True)
        worktree = self.root / "app-worktree"
        subprocess.run([*git, "worktree", "add", "-q", "--detach", str(worktree)], check=True)
        self.root = worktree
        self.assets.write_text(self.assets.read_text().replace("    max_concurrent: 1", "    max_concurrent: 1\n    effort_key: reasoning_effort"))
        (self.root / "brief.md").write_text("Deliver the next step.\n")
        spec = self.root / "next.launch.yaml"
        spec.write_text("role: implementer\ntitle: Next\nbrief: brief.md\n"
                        "rubric: {size: 1, uncertainty: 0, deps: 0, consequences: 1, verification: 0, coordination: 0}\n")
        rc, output = self.command("launch", str(spec), "--no-probe", "--available", "pool-a:gpt-6-2-sol")
        self.assertEqual(rc, 0, output)
        line = next(line for line in output.splitlines() if line.startswith("log: orch.py log "))
        self.assertIn("--repo actual-app", line)
        command, *flags = shlex.split(line.removeprefix("log: orch.py "))
        rc, output = self.command(command, *flags)
        self.assertEqual(rc, 0, output)
        _, output = self.select("select")
        self.assertIn("dispatch pool-a/", output)

    def test_queue_prints_executable_completion_for_each_exact_key(self):
        self.assets.write_text(self.assets.read_text().replace("max_concurrent: 1", "max_concurrent: 2"))
        custom = self.root / "custom ledger.jsonl"
        self.ledger = custom
        self.receipt("select", "owner/app#334", repo="app", role="reviewer")
        self.receipt("select", "next", repo="other", role="orchestrator")
        flags = ("--ledger", str(custom))
        rc, output = self.select("select", *flags)
        self.assertEqual(rc, 0, output)
        self.assertIn("at cap 2/2", output)
        commands = output.split("for each stopped occupant run its command: ", 1)[1].split("; then ", 1)[0]
        self.assertEqual(len(commands.split("; ")), 2)
        for cmd in commands.split("; "):
            with self.subTest(cmd=cmd):
                _, command, *arguments = shlex.split(cmd)
                self.assertIn("--assets", arguments)
                self.assertIn("--ledger", arguments)
                rc, output = self.command(command, *arguments)
                self.assertEqual(rc, 0, output)
                self.assertNotIn("has no earlier select", output)
        rows = [json.loads(row) for row in custom.read_text().splitlines()]
        self.assertEqual([(row["repo"], row["ref"], row["role"], row["event"]) for row in rows[-2:]],
                         [("app", "owner/app#334", "reviewer", "complete"), ("other", "next", "orchestrator", "complete")])
        _, output = self.select("select", *flags)
        self.assertIn("dispatch pool-a/", output)

    def test_queue_without_ref_prompts_for_real_item(self):
        self.receipt("select")
        rc, output = self.command("select", "--complexity", "standard", "--risk", "medium", "--available", "pool-a:gpt-6-2-sol")
        self.assertEqual(rc, 0, output)
        self.assertIn("queue this step", output)
        self.assertIn("and --ref <item>", output)
        self.assertNotIn("--ref 'this step'", output)

    def test_failure_admits_retry_again_and_infers_reviewer_role(self):
        self.log_select(role="reviewer")
        for message in ("socket hang up", "tool execution failed", "unexpected worker exit", "maximum context length exceeded"):
            with self.subTest(message=message):
                rc, output = self.command("failure", message, "--ref", "next", "--dry-run")
                self.assertEqual(rc, 0, output)
                self.assertIn("--role reviewer", output)
                self.assertIn("rerun orch.py select and log its new selection", output)
        self.log_select(role="implementer")

    def test_failure_with_ambiguous_role_asks_for_the_selection_role(self):
        self.log_select(role="reviewer")
        self.log_select(role="implementer")
        for message in ("socket hang up", "Too many requests: 40 requests per minute"):
            with self.subTest(message=message):
                before = self.ledger.read_text()
                rc, output = self.command("failure", message, "--ref", "next")
                self.assertEqual(rc, 1, output)
                self.assertIn("rerun failure with --role set to the role recorded on the selection receipt", output)
                self.assertNotIn("log: ", output)
                self.assertEqual(self.ledger.read_text(), before)
        rc, output = self.command("failure", "Too many requests: 40 requests per minute", "--ref", "next",
                                  "--role", "reviewer", "--dry-run")
        self.assertEqual(rc, 0, output)
        self.assertIn("--role reviewer", output)

    def test_failure_does_not_infer_a_role_from_a_legacy_receipt_without_one(self):
        self.receipt("select", "next", repo=self.root.name, omit=("role",))
        before = self.ledger.read_text()
        rc, output = self.command("failure", "unexpected worker exit", "--ref", "next")
        self.assertEqual(rc, 1, output)
        self.assertIn("rerun failure with --role", output)
        self.assertNotIn("log: ", output)
        self.assertEqual(self.ledger.read_text(), before)

    def test_failure_completion_releases_slot_and_retry_respects_competing_selection(self):
        self.log_select()
        rc, output = self.command("failure", "unexpected worker exit", "--ref", "next", "--dry-run")
        self.assertEqual(rc, 0, output)
        self.assertIn("rerun orch.py select and log its new selection", output)
        line = next(line for line in output.splitlines() if line.startswith("log: "))
        rc, output = self.command("log", *shlex.split(line.removeprefix("log: ")))
        self.assertEqual(rc, 0, output)
        self.assertNotIn("has no earlier select", output)
        _, output = self.select("select")
        self.assertIn("dispatch pool-a/", output)
        self.log_select(ref="competing")
        _, output = self.select("select")
        self.assertIn("instance pool-a at cap 1/1", output)
        self.assertIn("--ref competing", output)

    def test_rate_limit_completion_releases_slot_and_retry_waits_for_capacity(self):
        app, coordinator = "worker-app", self.root.name
        checkout = self.root / app
        checkout.mkdir()
        self.log_select(repo=app, role="reviewer")
        failure_args = ("failure", "Too many requests: 40 requests per minute", "--ref", "next",
                        "--provider", "pool-a", "--repo", str(checkout), "--dry-run", "--full")
        rc, output = self.command(*failure_args)
        self.assertEqual(rc, 0, output)
        self.assertIn("class: rate-limit", output)
        self.assertIn("retries: 0/2", output)
        self.assertIn("retry once after 60s", output)
        self.assertEqual(output.count("rerun orch.py select and log its new selection"), 1)

        hint = next(line.removeprefix("log: ") for line in output.splitlines() if line.startswith("log: "))
        rc, output = self.command("log", *shlex.split(hint))
        self.assertEqual(rc, 0, output)
        self.assertNotIn("has no earlier select", output)
        completed = json.loads(self.ledger.read_text().splitlines()[-1])
        self.assertEqual((completed["repo"], completed["ref"], completed["role"], completed["failure_class"]),
                         (app, "next", "reviewer", "rate-limit"))

        for command, expected in (("select", 0), ("defer", 5)):
            rc, output = self.select(command)
            self.assertEqual(rc, expected, output)
            self.assertIn("dispatch pool-a/", output)
        self.log_select(ref="competing", repo=coordinator)
        for command in ("select", "defer"):
            rc, output = self.select(command)
            self.assertEqual(rc, 0, output)
            self.assertIn("instance pool-a at cap 1/1", output)
            self.assertIn("--ref competing", output)

        self.receipt("complete", ref="competing", repo=coordinator, outcome="ok")
        for retries, action in ((1, "fresh context with a progress summary"), (2, "stop retrying next")):
            with self.subTest(retries=retries):
                self.log_select(repo=app, role="reviewer")
                rc, output = self.command(*failure_args)
                self.assertEqual(rc, 0, output)
                self.assertIn(f"retries: {retries}/2", output)
                self.assertIn(action, output)
                hint = next(line.removeprefix("log: ") for line in output.splitlines() if line.startswith("log: "))
                rc, output = self.command("log", *shlex.split(hint))
                self.assertEqual(rc, 0, output)
                self.assertNotIn("has no earlier select", output)

    def test_capped_failure_history_ignores_another_repos_same_item_and_role(self):
        self.log_select()
        for _ in range(2):
            self.receipt("complete", "next", repo="elsewhere", outcome="failed", failure_class="unknown")
        _, output = self.command("failure", "unexpected worker exit", "--ref", "next", "--dry-run", "--full")
        self.assertIn("retries: 0/2", output)
        self.assertIn("retry once", output)
        for _ in range(2):
            self.receipt("complete", "next", repo=self.root.name, outcome="failed", failure_class="unknown")
        _, output = self.command("failure", "unexpected worker exit", "--ref", "next", "--role", "implementer", "--dry-run")
        self.assertIn("stop retrying next", output)
        self.assertNotIn("rerun orch.py select", output)

    def test_log_accepts_ambiguous_unscoped_alias_for_historical_receipts(self):
        self.assets.write_text("providers:\n"
                               "  - id: pool-a\n    max_concurrent: 1\n    aliases: {first: [default]}\n"
                               "  - id: pool-b\n    max_concurrent: 1\n    aliases: {second: [default]}\n")
        self.log_select(provider="default")
        row = json.loads(self.ledger.read_text())
        self.assertEqual(row["provider"], "default")
        self.assertNotIn("provider_instance", row)

    def test_log_does_not_crash_on_malformed_providers(self):
        self.assets.write_text("providers: 5\n")
        self.log_select()
        self.assertNotIn("provider_instance", json.loads(self.ledger.read_text()))

    def test_implicit_reviewer_can_refresh_its_slot(self):
        self.log_select(role="reviewer")
        rc, output = self.select("select", "--implementer", "claude-sonnet-5-5")
        self.assertEqual(rc, 0, output)
        self.assertIn("dispatch reviewer pool-a/", output)

    def test_orchestrator_phase_without_a_phase_action_still_needs_a_slot(self):
        self.receipt("select", role="orchestrator")
        rc, output = self.command("select", "--role", "orchestrator", "--coordination", "0",
                                  "--phase", "plan", "--current", "pool-a:gpt-6-2-sol@high",
                                  "--available", "pool-a:gpt-6-2-sol")
        self.assertEqual(rc, 0, output)
        self.assertIn("instance pool-a at cap 1/1", output)

    def test_hold_is_ignored_in_attempt_history(self):
        self.receipt("select", "held")
        self.receipt("instance-hold", "held")
        runs, _ = orch._ledger.read_ledger_refs(str(self.ledger))
        self.assertEqual(runs["held", "implementer"]["pos"], 0)
