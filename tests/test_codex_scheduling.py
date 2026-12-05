import json
import os
from pathlib import Path
import shlex
import tempfile
import unittest

from tests._isolation import isolate_module as setUpModule, run_cli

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
            "discovery: discovery.json\n"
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

    def run_orch(self, *argv, expected=0, dispatched=False):
        env = {**os.environ, "PATH": str(self.bin), "CODEX_HOME": str(self.root / "another home"),
               "AO_CODEX_TEST_LOG": str(self.log)}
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

    def test_resume_schedule_can_render_on_exhaustion_and_checks_state_at_execution(self):
        self.assets.write_text(
            "providers:\n  - id: codex\n    status: exhausted\n    exhausted_until: 2026-11-21T00:00:00Z\n",
            encoding="utf-8",
        )
        self.run_orch("schedule-codex", "resume", "example", "--spec", self.spec, "--session", SESSION,
                      "--at", "2026-11-21T00:02:00Z")
        runtime = ("launch", self.spec, "--harness", "codex", "--resume", SESSION, "--run-resume=Continue.")
        self.run_orch(*runtime, expected=2)
        (self.root / "discovery.json").write_text(json.dumps(
            {"harness": "codex", "observed_at": NOW, "offers": ["codex:gpt-6.2-sol"]}))

        home = self.root / "quota pool"
        sessions = home / "sessions" / "2026" / "11" / "20"
        sessions.mkdir(parents=True)
        row = ORCH.parents[3] / "tests" / "fixtures" / "golden" / "input" / "codex-sessions" / "2026" / "11" / "20"
        quota = next(row.glob(f"*{SESSION}.jsonl"))
        rollout = sessions / quota.name
        usage = {"timestamp": NOW, "payload": {"type": "token_count", "rate_limits": {
            "primary": {"used_percent": 30, "window_minutes": 300, "resets_at": "2026-11-20T23:00:00Z"}}}}
        lines = quota.read_text().splitlines()
        rollout.write_text("\n".join([*lines[:-1], json.dumps(usage), lines[-1]]) + "\n")
        self.assets.write_text(
            f"providers:\n  - id: codex\n    status: exhausted\n    exhausted_until: 2026-11-20T20:00:00Z\n"
            f"    probe: {{kind: codex, codex_home: '{home}'}}\n",
            encoding="utf-8",
        )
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
