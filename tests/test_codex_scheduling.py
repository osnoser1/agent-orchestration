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
        (self.repo / ".agents").mkdir()
        (self.repo / ".agents/orchestration.md").write_text("- Repo-name: example\n")
        self.home = self.root / "another home"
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
        self.codex.write_text(
            '#!/bin/sh\nprintf "%s\\n" "$CODEX_HOME" "$@" > "$AO_CODEX_TEST_LOG"\n'
            + "printf '%s\\n' " + " ".join(shlex.quote(json.dumps(row)) for row in (
                {"type": "thread.started", "thread_id": SESSION}, {"type": "turn.started"}, {"type": "turn.completed"},
            )) + "\n", encoding="utf-8")
        self.codex.chmod(0o700)

    def run_orch(self, *argv, expected=0, dispatched=False, now=NOW):
        env = {**os.environ, "PATH": str(self.bin), "CODEX_HOME": str(self.home),
               "AO_CODEX_TEST_LOG": str(self.log)}
        proc = run_cli(ORCH, *map(str, argv), "--assets", str(self.assets), "--now", now, "--full",
                       cwd=self.root, env=env, capture_output=True, text=True)
        self.assertEqual(proc.returncode, expected, proc.stdout + proc.stderr)
        self.assertEqual(proc.stderr, "")
        self.assertEqual(self.log.exists(), dispatched)
        return proc.stdout.splitlines()

    def rendered(self, command, *, cwd=None, expected=0, dispatched=False):
        env = {**os.environ, "PATH": str(self.bin), "CODEX_HOME": str(self.home),
               "AO_CODEX_TEST_LOG": str(self.log)}
        self.assertEqual(command[1], str(ORCH))
        result = run_cli(ORCH, *command[2:], cwd=cwd or self.root, env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(self.log.exists(), dispatched)
        return result.stdout

    def launch_args(self):
        return ("launch", self.spec, "--harness", "codex", "--no-probe", "--out", self.payload)

    def test_launch_and_render_one_shot_without_execution(self):
        self.run_orch(*self.launch_args())
        payload = json.loads(self.payload.read_text())
        intent = payload["intent"]
        self.assertEqual(intent["target"]["cwd"], str(self.repo))
        self.assertEqual(intent["operation"], "launch")
        self.assertIn("100%", intent["message"])
        self.assertEqual(intent["target"]["service_tier"], "fast")
        self.assertIn("--dispatch", shlex.split(payload["command"]))
        self.assertNotIn("argv", payload)

        self.run_orch(*self.launch_args(), "--resume", SESSION)
        payload = json.loads(self.payload.read_text())
        self.assertEqual(payload["intent"]["operation"], "resume")
        self.assertEqual(payload["intent"]["target"]["session"], SESSION)
        self.assertEqual(payload["intent"]["target"]["service_tier"], "fast")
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
        self.assertIn("--setenv=CODEX_HOME=" + str(self.home), args)
        self.assertIn("--scheduled-token", command)
        self.assertIn("--expand-environment=no", args)
        self.assertIn("installation is authorized", decision)

    def test_resume_schedule_can_render_on_exhaustion_and_checks_state_at_execution(self):
        self.assets.write_text(
            "providers:\n  - id: codex\n    status: exhausted\n    exhausted_until: 2001-11-21T00:00:00Z\n"
            "    probe: {kind: codex, codex_profile: example-profile}\n",
            encoding="utf-8",
        )
        self.home.mkdir()
        (self.home / "example-profile.config.toml").write_text('model_provider = "openai"\n')
        runs, _, _, _ = self.run_orch("schedule-codex", "resume", "example", "--spec", self.spec, "--session", SESSION,
                                      "--at", "2001-11-21T00:02:00Z", "--repo", self.repo,
                                      "--codex-profile", "example-profile", "--ref", "quota-example",
                                      now="2001-11-20T21:00:00Z")
        command = shlex.split(runs.removeprefix("runs: "))
        self.assertIn("original directory", self.rendered(command, expected=3))
        self.assertIn("readable rollout", self.rendered(command, cwd=self.repo, expected=3))

        sessions = self.home / "sessions" / "2026" / "11" / "20"
        sessions.mkdir(parents=True)
        row = ORCH.parents[3] / "tests" / "fixtures" / "golden" / "input" / "codex-sessions" / "2026" / "11" / "20"
        quota = next(row.glob(f"*{SESSION}.jsonl"))
        rollout = sessions / quota.name
        rollout.write_bytes(quota.read_bytes().replace(b"2026-11-", b"2001-11-"))
        self.assets.write_text(
            "providers:\n  - id: codex\n    status: exhausted\n    exhausted_until: 2001-11-20T20:00:00Z\n"
            f"    probe: {{kind: codex, codex_home: '{self.home}', codex_profile: example-profile}}\n",
            encoding="utf-8",
        )
        self.assertIn("ref: quota-example", self.rendered(command, cwd=self.repo, dispatched=True))
        self.assertEqual(self.log.read_text().splitlines()[:5],
                         [str(self.home), "exec", "--profile", "example-profile", "resume"])
        self.assertIn('service_tier="default"', self.log.read_text().splitlines())
        self.log.unlink()
        self.assertIn("existing attempt", self.rendered(command, cwd=self.repo, expected=3))
        lines = rollout.read_text().splitlines()
        terminal = json.loads(lines[-1])
        del terminal["payload"]["error"]
        terminal["timestamp"] = "2001-11-20T20:00:00Z"
        rollout.write_text("\n".join([*lines[:-1], json.dumps(terminal), ""]))
        self.assertIn("current status", self.rendered(command, cwd=self.repo, expected=3))

    def test_launch_with_default_tier_pins_override(self):
        self.assets.write_text("providers:\n  - id: codex\n    status: ok\n", encoding="utf-8")
        self.run_orch(*self.launch_args())
        payload = json.loads(self.payload.read_text())
        self.assertIn("SERVICE_TIER: default", payload["intent"]["message"])
        self.assertIn("unknown: provider, model, effort, service_tier",
                      self.rendered(shlex.split(payload["command"]), dispatched=True))
        self.assertIn('service_tier="default"', self.log.read_text().splitlines())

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
        self.assertIn("probe.codex_profile", self.run_orch(*self.launch_args(), expected=1)[-1])
        self.assets.write_text(
            "providers:\n  - id: other\n    probe: {kind: codex, codex_profile: other-account}\n")
        self.home.mkdir()
        (self.home / "other-account.config.toml").write_text('model_provider = "openai"\n')
        self.run_orch(*self.launch_args(), "--codex-profile", "other-account")
        self.assertEqual(json.loads(self.payload.read_text())["intent"]["target"]["profile"], "other-account")
        self.spec.write_text(spec.replace("strategy: root", "strategy: worktree, base: main"))
        self.assertIn("existing_worktree", self.run_orch(*self.launch_args(), expected=1)[-1])
        self.assertFalse(self.payload.exists())
