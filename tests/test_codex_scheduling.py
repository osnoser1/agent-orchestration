import json
import os
from pathlib import Path
import shlex
import sys
import tempfile
import unittest

from tests._isolation import isolate_module, run_cli

setUpModule = isolate_module

ORCH = Path(__file__).resolve().parents[1] / "skills/agent-orchestration/scripts/orch.py"
SESSION = "00000000-0000-4000-8000-000000000001"
NOW = "2026-11-20T21:00:00Z"


class CodexScheduling(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="ao-codex-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / "space and 'quote"
        self.repo.mkdir()
        self.assets = self.root / "assets.yaml"
        self.spec = self.root / "example.launch.yaml"
        self.payload = self.root / "resume.json"
        (self.root / "brief.md").write_text("First line.\nSecond line with $HOME and 100%.\n", encoding="utf-8")
        self.spec.write_text(
            "role: implementer\n"
            "title: Example work\n"
            "repo: %r\n" % str(self.repo) +
            "brief: brief.md\n"
            "rubric: {size: 0, uncertainty: 0, deps: 0, consequences: 0, verification: 0, coordination: 0}\n"
            "available: [codex:gpt-6.2-sol]\n"
            "workspace: {strategy: root}\n",
            encoding="utf-8",
        )
        self.assets.write_text("providers:\n  - id: codex\n    status: ok\n    service_tier: fast\n", encoding="utf-8")
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.codex = self.bin / "codex"
        self.log = self.root / "codex-argv.txt"
        self.codex.write_text('#!/bin/sh\nprintf "%s\\n" "$CODEX_HOME" "$@" > "$AO_CODEX_TEST_LOG"\n', encoding="utf-8")
        self.codex.chmod(0o700)

    def run_orch(self, *argv, expected=0, dispatched=False, home=None, harness=None):
        env = {**os.environ, "PATH": str(self.bin), "CODEX_HOME": str(self.root / "another home"),
               "AO_CODEX_TEST_LOG": str(self.log)}
        if harness is not None:
            env["AGENT_ORCHESTRATION_HARNESS"] = harness
        if home is not None:
            env["HOME"] = str(home)
        proc = run_cli(ORCH, *map(str, argv), "--assets", str(self.assets), "--now", NOW, "--full",
                       cwd=self.root, env=env, capture_output=True, text=True)
        self.assertEqual(proc.returncode, expected, proc.stdout + proc.stderr)
        self.assertEqual(proc.stderr, "")
        self.assertEqual(self.log.exists(), dispatched)
        return proc.stdout.splitlines()

    def launch_args(self):
        return ("launch", self.spec, "--harness", "codex", "--no-probe", "--out", self.payload)

    def test_launch_and_render_one_shot_without_execution(self):
        self.run_orch(*self.launch_args())
        payload = json.loads(self.payload.read_text())
        self.assertEqual(payload["argv"][:4], ["codex", "exec", "-C", str(self.repo)])
        self.assertEqual(payload["argv"][-2], "--")
        self.assertIn("100%", payload["argv"][-1])
        self.assertIn('service_tier="fast"', payload["argv"])
        self.assertEqual(shlex.split(payload["command"])[5:-2], payload["argv"])
        self.assertIn(f"CODEX_HOME={payload['codexHome']}", shlex.split(payload["command"]))

        self.run_orch(*self.launch_args(), "--resume", SESSION)
        payload = json.loads(self.payload.read_text())
        self.assertEqual(payload["argv"][:3], ["codex", "exec", "resume"])
        self.assertEqual(payload["argv"][-3:-1], ["--", SESSION])
        self.assertIn('service_tier="fast"', payload["argv"])
        prompt = "It's 100% ready. Continue with $literal."
        (self.root / "custom-catalog.yaml").write_bytes((ORCH.parents[1] / "catalog.yaml").read_bytes())
        runs, timer, _, decision = self.run_orch(
            "schedule-codex", "resume", "example", "--spec", self.spec, "--session", SESSION,
            "--at", "2026-11-21T08:15:00-05:00", "--prompt", prompt, "--catalog", "custom-catalog.yaml",
        )
        command = shlex.split(runs.removeprefix("runs: "))
        args = shlex.split(timer.removeprefix("timer: "))
        self.assertEqual(command[1:7], [str(ORCH), "launch", str(self.spec), "--harness", "codex", "--resume"])
        self.assertIn("--run-resume=" + prompt, command)
        self.assertEqual(command[-2:], ["--catalog", str(self.root / "custom-catalog.yaml")])
        self.assertEqual(args[args.index("--") + 1:], command)
        self.assertIn("--on-calendar=2026-11-21 13:15:00 UTC", args)
        self.assertIn(f"--working-directory={self.root}", args)
        self.assertIn("--setenv=CODEX_HOME=" + payload["codexHome"], args)
        self.assertIn("--expand-environment=no", args)
        self.assertIn("installation is authorized", decision)

    def schedule_resume(self, *options, **kwargs):
        return self.run_orch("schedule-codex", "resume", "example", "--spec", self.spec,
                             "--session", SESSION, "--at", "2026-11-21T00:02:00Z", *options, **kwargs)

    def write_managed_plan(self, plans):
        plans.mkdir()
        (plans / "batch.md").write_text("# Batch plan\n\n## Current state\n\n")
        self.run_orch("item", "batch", "First item", "--new", "--plans-dir", plans)
        spec = self.spec.read_text().replace("role: implementer", "role: orchestrator")
        self.spec.write_text(spec + f'plan: "{plans.relative_to(self.root)}/batch.md"\nmulti_item: true\n')

    def test_scheduled_resume_round_trips_with_external_managed_plan(self):
        plans = self.root / "external plans"
        self.write_managed_plan(plans)
        sessions = self.root / "another home" / "sessions" / "2026" / "11" / "20"
        sessions.mkdir(parents=True)
        fixtures = ORCH.parents[3] / "tests/fixtures/golden/input/codex-sessions/2026/11/20"
        rollout = next(fixtures.glob(f"*{SESSION}.jsonl"))
        (sessions / rollout.name).write_bytes(rollout.read_bytes())

        runs, timer, *_ = self.schedule_resume("--plans-dir", plans)
        command = shlex.split(runs.removeprefix("runs: "))
        timer_args = shlex.split(timer.removeprefix("timer: "))
        self.assertEqual(timer_args[timer_args.index("--") + 1:], command)
        self.run_orch(*command[2:], dispatched=True)
        self.assertEqual(self.log.read_text().splitlines()[-2:], [
            SESSION, "Continue the assigned work and report the outcome.",
        ])

    def test_scheduled_resume_makes_relative_plans_dir_absolute(self):
        (self.root / "external plans").mkdir()
        runs, *_ = self.schedule_resume("--plans-dir", "external plans", "--repo", self.repo)
        command = shlex.split(runs.removeprefix("runs: "))
        self.assertEqual(command[command.index("--plans-dir") + 1], str(self.root / "external plans"))

    def test_scheduled_resume_rejects_missing_plans_dir(self):
        lines = self.schedule_resume("--plans-dir", "missing", expected=1)
        self.assertTrue(lines[0].startswith("error:"))
        self.assertIn("action: pass an existing directory in --plans-dir", lines[-1])

    def test_scheduled_resume_rejects_file_as_plans_dir(self):
        lines = self.schedule_resume("--plans-dir", self.spec, expected=1)
        self.assertTrue(lines[0].startswith("error:"))
        self.assertIn("action: pass an existing directory in --plans-dir", lines[-1])

    def test_scheduled_resume_rejects_external_managed_plan_without_plans_dir(self):
        self.write_managed_plan(self.root / "external plans")
        lines = self.schedule_resume(expected=1)
        launch = self.run_orch(*self.launch_args(), "--resume", SESSION, expected=1)
        self.assertTrue(lines[0].startswith("error:"))
        self.assertEqual(lines[-1], launch[-1])
        self.assertIn("top level of the board plans directory", lines[-1])

    def test_scheduled_resume_rejects_managed_plan_without_items(self):
        plans = self.root / "plans"
        self.write_managed_plan(plans)
        (plans / "batch.md").write_text("# Batch plan\n\n## Current state\n\n")
        lines = self.schedule_resume(expected=1)
        launch = self.run_orch(*self.launch_args(), "--resume", SESSION, expected=1)
        self.assertTrue(lines[0].startswith("error:"))
        self.assertEqual(lines[-1], launch[-1])
        self.assertIn("add an Items table", lines[-1])

    def assert_resume_refused(self, diagnostic, *options):
        launch = self.run_orch(*self.launch_args(), "--resume", SESSION, *options, expected=1)
        self.assertTrue(any(diagnostic in line for line in launch), launch)

        schedule = self.schedule_resume(*options, expected=1)
        self.assertTrue(any(diagnostic in line for line in schedule), schedule)
        self.assertTrue(schedule[0].startswith("error:"), schedule)
        self.assertIn("action:", schedule[-1])
        self.assertFalse(any(line.startswith(("runs:", "timer:")) for line in schedule), schedule)

    def write_plan_spec(self, *, orchestrator=True):
        spec = self.spec.read_text()
        if orchestrator:
            spec = spec.replace("role: implementer", "role: orchestrator")
        self.spec.write_text(spec + "plan: plan.md\n")
        return self.root / "plan.md"

    def test_scheduled_resume_rejects_missing_plan(self):
        self.write_plan_spec()
        self.assert_resume_refused("is not readable")

    def test_scheduled_resume_rejects_plan_without_current_state(self):
        plan = self.write_plan_spec()
        plan.write_text("# Example plan\n")
        self.assert_resume_refused('add a "## Current state" section')

    def test_scheduled_resume_rejects_oversized_plan(self):
        plan = self.write_plan_spec()
        plan.write_text("# Example plan\n\n## Current state\nReady.\n\n## Notes\n" + "x" * (41 * 1024))
        self.assert_resume_refused("bring the file under 40 KB")

    def test_scheduled_resume_rejects_multi_item_for_implementer(self):
        plan = self.write_plan_spec(orchestrator=False)
        plan.write_text("# Example plan\n\n## Current state\n")
        self.run_orch("item", "plan", "First item", "--new", "--plans-dir", self.root)
        self.spec.write_text(self.spec.read_text() + "multi_item: true\n")
        self.assert_resume_refused("plan: give a plan file for role orchestrator", "--plans-dir", self.root)

    def test_scheduled_resume_rejects_worktree_creation(self):
        spec = self.spec.read_text().replace("strategy: root", "strategy: worktree, base: main")
        self.spec.write_text(spec)
        self.assert_resume_refused("set workspace.strategy to existing_worktree")

    def test_scheduled_resume_rejects_missing_spec_repo(self):
        spec = self.spec.read_text().replace(repr(str(self.repo)), "missing-repo")
        self.spec.write_text(spec)
        self.assert_resume_refused("pass an existing repository or worktree directory in the launch spec")

    def test_scheduled_resume_rejects_missing_existing_worktree(self):
        spec = self.spec.read_text().replace("strategy: root", "strategy: existing_worktree, worktree_path: missing")
        self.spec.write_text(spec)
        self.assert_resume_refused("pass an existing repository or worktree directory in the launch spec")

    def test_scheduled_resume_accepts_ambiguous_alias_with_codex_offer(self):
        self.assets.write_text(self.assets.read_text() +
                               "  - {id: first, aliases: [shared]}\n"
                               "  - {id: second, aliases: [shared]}\n")
        self.spec.write_text(self.spec.read_text().replace(
            "[codex:gpt-6.2-sol]", "[shared:gpt-6.2-sol, codex:gpt-6.2-sol]",
        ))
        _, timer, *_ = self.schedule_resume()
        self.assertTrue(timer.startswith("timer: "))

    def test_scheduled_resume_from_t3_accepts_codex_scoped_alias(self):
        self.assets.write_text(self.assets.read_text() +
                               "  - id: local\n"
                               "    aliases: {codex: [codex-only]}\n"
                               "    probe: {kind: codex, codex_home: ~/local-codex}\n")
        self.spec.write_text(self.spec.read_text().replace("codex:gpt-6.2-sol", "codex-only:claude-opus-5-5"))
        _, timer, *_ = self.schedule_resume(harness="t3")
        self.assertTrue(timer.startswith("timer: "))

    def test_scheduled_resume_names_unreadable_catalog(self):
        catalog = self.root / "custom-catalog.yaml"
        for reason in ("missing", "invalid encoding"):
            with self.subTest(reason=reason):
                if reason == "invalid encoding":
                    catalog.write_bytes(b"\xff")
                lines = self.schedule_resume("--catalog", catalog.name, expected=1)
                self.assertTrue(lines[0].startswith("error:"), lines)
                self.assertIn(str(catalog), "\n".join(lines))
                self.assertIn("action:", lines[-1])
                self.assertFalse(any(line.startswith(("runs:", "timer:")) for line in lines), lines)

    def test_scheduled_resume_resolves_parent_after_symlink(self):
        actual_parent = self.root / "actual"
        child = actual_parent / "child"
        child.mkdir(parents=True)
        (self.root / "link").symlink_to(child, target_is_directory=True)
        (self.root / "plans").mkdir()
        plans = actual_parent / "plans"
        self.write_managed_plan(plans)
        alias = "link/../plans"
        self.run_orch(*self.launch_args(), "--resume", SESSION, "--plans-dir", alias)
        runs, *_ = self.schedule_resume("--plans-dir", alias)
        args = shlex.split(runs.removeprefix("runs: "))
        self.assertEqual(args[args.index("--plans-dir") + 1], str(plans))

        equivalent = self.root / "plans alias"
        equivalent.symlink_to(plans, target_is_directory=True)
        runs, *_ = self.schedule_resume("--plans-dir", "actual/../plans alias")
        args = shlex.split(runs.removeprefix("runs: "))
        self.assertEqual(args[args.index("--plans-dir") + 1], str(equivalent))

    def test_scheduled_resume_expands_and_checks_plans_dir_under_home(self):
        home = self.root / "custom home"
        home.mkdir()
        lines = self.schedule_resume("--plans-dir=~/plans", home=home, expected=1)
        self.assertIn("action: pass an existing directory in --plans-dir", lines[-1])
        plans = home / "plans"
        self.write_managed_plan(plans)
        runs, *_ = self.schedule_resume("--plans-dir=~/plans", home=home)
        args = shlex.split(runs.removeprefix("runs: "))
        self.assertEqual(args[args.index("--plans-dir") + 1], str(plans))

    def test_scheduled_resume_default_output(self):
        runs, timer, *_ = self.schedule_resume()
        command = shlex.join([
            sys.executable, str(ORCH), "launch", str(self.spec), "--harness", "codex",
            "--resume", SESSION, "--assets", str(self.assets),
            "--run-resume=Continue the assigned work and report the outcome.",
        ])
        timer_prefix = shlex.join([
            "systemd-run", "--user", "--expand-environment=no", "--service-type=exec",
            "--unit=example", f"--working-directory={self.root}", "--on-calendar=2026-11-21 00:02:00 UTC",
            "--timer-property=RemainAfterElapse=no", f"--setenv=CODEX_HOME={self.root / 'another home'}",
            "--setenv=PATH", "--",
        ])
        self.assertEqual(runs, "runs: " + command)
        self.assertEqual(timer, f"timer: {timer_prefix} {command}")

    def test_resume_schedule_can_render_on_exhaustion_and_checks_state_at_execution(self):
        self.assets.write_text(
            "providers:\n  - id: codex\n    status: exhausted\n    exhausted_until: 2026-11-21T00:00:00Z\n",
            encoding="utf-8",
        )
        self.run_orch("schedule-codex", "resume", "example", "--spec", self.spec, "--session", SESSION,
                      "--at", "2026-11-21T00:02:00Z")
        runtime = ("launch", self.spec, "--harness", "codex", "--resume", SESSION, "--run-resume=Continue.", "--no-probe")
        self.run_orch(*runtime, expected=3)

        home = self.root / "quota pool"
        sessions = home / "sessions" / "2026" / "11" / "20"
        sessions.mkdir(parents=True)
        row = ORCH.parents[3] / "tests" / "fixtures" / "golden" / "input" / "codex-sessions" / "2026" / "11" / "20"
        quota = next(row.glob(f"*{SESSION}.jsonl"))
        rollout = sessions / quota.name
        rollout.write_bytes(quota.read_bytes())
        self.assets.write_text(
            f"providers:\n  - id: codex\n    status: exhausted\n    exhausted_until: 2026-11-20T20:00:00Z\n"
            f"    probe: {{kind: codex, codex_home: '{home}'}}\n",
            encoding="utf-8",
        )
        runtime = runtime[:-1]  # Use the real local quota probe at wakeup.
        self.run_orch(*runtime, "--codex-profile", "example-profile", dispatched=True)
        self.assertEqual(self.log.read_text().splitlines()[:5],
                         [str(home), "exec", "--profile", "example-profile", "resume"])
        self.assertIn('service_tier="default"', self.log.read_text().splitlines())
        self.log.unlink()
        lines = rollout.read_text().splitlines()
        terminal = json.loads(lines[-1])
        del terminal["payload"]["error"]
        terminal["timestamp"] = "2026-11-20T20:00:00Z"
        rollout.write_text("\n".join([*lines[:-1], json.dumps(terminal)]))
        self.assertIn("check the session's current status", self.run_orch(*runtime)[-1])

    def test_due_timer_respects_pause_recorded_after_scheduling(self):
        self.run_orch("schedule-codex", "resume", "example", "--spec", self.spec, "--session", SESSION,
                      "--at", "2026-11-21T00:02:00Z")
        plans = self.root / "plans"
        plans.mkdir()
        (plans / "release.md").write_text("# Release\n\n## Current state\n", encoding="utf-8")
        self.run_orch("item", "release", "Prepare release", "--state", "running", "--thread", SESSION,
                      "--thread-harness", "codex", "--ref", "#42")
        self.run_orch("pause", "--plan", "release", "--ref", "#42", "--reason", "Release approval pending")
        out = self.run_orch("launch", self.spec, "--harness", "codex", "--resume", SESSION,
                            "--run-resume=Continue.", "--no-probe")
        self.assertEqual(out, ["action: hold ref release/#42 until the owner resumes it"])

    def test_launch_with_default_tier_pins_override(self):
        self.assets.write_text("providers:\n  - id: codex\n    status: ok\n", encoding="utf-8")
        self.run_orch(*self.launch_args())
        payload = json.loads(self.payload.read_text())
        self.assertIn('service_tier="default"', payload["argv"])
        self.assertIn("SERVICE_TIER: default", payload["message"])

    def test_routines_and_invalid_combinations(self):
        self.assets.write_text("preferences: {tick: {interval_minutes: 17}}\n", encoding="utf-8")
        runs, timer, _ = self.run_orch("schedule-codex", "tick", "example", "--mine", "example-owner")
        self.assertIn("--from codex", runs)
        self.assertIn("--mine example-owner", runs)
        self.assertIn("--on-unit-inactive=17m", timer)
        runs, timer, _ = self.run_orch("schedule-codex", "board", "example", "--calendar", "hourly", "--publish", "board.json")
        self.assertIn("--reconcile --publish", runs)
        self.assertIn("--on-calendar=hourly", timer)
        self.assets.write_text("providers: [{id: codex, status: ok}]\n", encoding="utf-8")
        self.assertIn("block-form providers", self.run_orch("schedule-codex", "resume", "example", "--spec", self.spec,
                                                          "--session", SESSION, "--at", "2026-11-21T00:02:00Z", expected=1)[-1])
        self.assertIn("explicit --calendar", self.run_orch("schedule-codex", "board", "example", expected=1)[-1])
        self.assertIn("session UUID", self.run_orch(*self.launch_args(), "--resume=--last", expected=1)[-1])

    def test_named_provider_and_worktree_have_actionable_fallbacks(self):
        spec = self.spec.read_text()
        self.spec.write_text(spec.replace("codex:gpt", "other:gpt"))
        self.assertIn("--codex-profile", self.run_orch(*self.launch_args(), expected=1)[-1])
        self.run_orch(*self.launch_args(), "--codex-profile", "other-account")
        self.assertIn("other-account", json.loads(self.payload.read_text())["argv"])
        self.spec.write_text(spec.replace("strategy: root", "strategy: worktree, base: main"))
        self.assertIn("existing_worktree", self.run_orch(*self.launch_args(), expected=1)[-1])
        self.assertFalse(self.payload.exists())

    def test_schedule_rejects_duplicate_provider_ids_before_rendering_timer(self):
        self.assets.write_text('providers:\n  - id: claude\n  - id: Claude\n')
        original = self.assets.read_bytes()
        for job, options in (
            ('tick', ()),
            ('tick', ('--calendar', 'hourly')),
            ('resume', ('--spec', self.spec, '--session', SESSION, '--at', '2026-11-21T00:02:00Z')),
        ):
            with self.subTest(job=job):
                lines = self.run_orch('schedule-codex', job, 'example', *options, expected=1, home=self.root)
                output = '\n'.join(lines)
                self.assertIn("duplicate canonical provider ID 'Claude' in assets.yaml; merge entries, keep the most restrictive state, and retry", output)
                self.assertNotIn('timer:', output)
                self.assertEqual(self.assets.read_bytes(), original)
