from contextlib import redirect_stdout
import importlib.util
import io
import json
import os
from pathlib import Path
import shlex
import tempfile
import unittest
from unittest.mock import patch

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
            "workspace: {strategy: root}\n",
            encoding="utf-8",
        )
        self.assets.write_text("providers:\n  - id: codex\n    status: ok\n    service_tier: fast\n", encoding="utf-8")
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.codex = self.bin / "codex"
        self.log = self.root / "codex-argv.txt"
        self.codex.write_text(
            '''#!/bin/sh
printf "%s\\n" "$CODEX_HOME" "$@" > "$AO_CODEX_TEST_LOG"
for token in "$@"; do
    case "$token" in
        model_reasoning_effort=*) effort=${token#*=} ;;
        service_tier=*) tier=${token#*=} ;;
    esac
done
if [ -n "$AO_CODEX_TEST_ROLLOUT" ]; then
    printf '%s\\n' '{"type":"thread.started","thread_id":"00000000-0000-4000-8000-000000000001"}'
    printf '%s\\n' '{"type":"turn.started","turn_id":"turn-example"}'
    printf '%s\\n' '{"type":"event_msg","payload":{"type":"task_started","turn_id":"turn-example"}}' >> "$AO_CODEX_TEST_ROLLOUT"
    printf '{"type":"turn_context","payload":{"turn_id":"turn-example","model":"gpt-6.2-sol","effort":%s,"service_tier":%s}}\\n' "$effort" "$tier" >> "$AO_CODEX_TEST_ROLLOUT"
fi
''', encoding="utf-8")
        self.codex.chmod(0o700)

    def run_orch(self, *argv, expected=0, dispatched=False, rollout=None):
        env = {**os.environ, "PATH": str(self.bin), "CODEX_HOME": str(self.root / "another home"),
               "AO_CODEX_TEST_LOG": str(self.log), "AO_CODEX_TEST_ROLLOUT": str(rollout or "")}
        proc = run_cli(ORCH, *map(str, argv), "--assets", str(self.assets), "--now", NOW, "--full",
                       cwd=self.root, env=env, capture_output=True, text=True)
        self.assertEqual(proc.returncode, expected, proc.stdout + proc.stderr)
        self.assertEqual(proc.stderr, "")
        self.assertEqual(self.log.exists(), dispatched)
        return proc.stdout.splitlines()

    def rollout_file(self, home):
        day = home / "sessions" / "2026" / "11" / "20"
        day.mkdir(parents=True, exist_ok=True)
        return day / f"rollout-2026-11-20T20-00-00-{SESSION}.jsonl"

    def launch_args(self):
        return ("launch", self.spec, "--harness", "codex", "--no-probe", "--out", self.payload)

    def test_launch_and_render_one_shot_without_execution(self):
        self.run_orch(*self.launch_args())
        payload = json.loads(self.payload.read_text())
        command = shlex.split(payload["command"])
        self.assertEqual(command[1:4], [str(ORCH), "launch", "--dispatch"])
        self.assertNotIn("argv", payload)
        self.assertIn("SERVICE_TIER: fast", payload["message"])
        receipt = json.loads(Path(command[-1]).read_text())
        self.assertEqual(receipt["operation"], "dispatch")
        self.assertEqual(receipt["requested"]["tier"], "fast")

        self.run_orch(*self.launch_args(), "--resume", SESSION)
        payload = json.loads(self.payload.read_text())
        receipt = json.loads(Path(shlex.split(payload["command"])[-1]).read_text())
        self.assertEqual(receipt["operation"], "resume")
        self.assertEqual(receipt["destination"], SESSION)
        prompt = "It's 100% ready. Continue with $literal."
        runs, timer, _, decision = self.run_orch(
            "schedule-codex", "resume", "example", "--spec", self.spec, "--session", SESSION,
            "--at", "2026-11-21T08:15:00-05:00", "--prompt", prompt, "--catalog", "custom-catalog.yaml",
        )
        command = shlex.split(runs.removeprefix("runs: "))
        args = shlex.split(timer.removeprefix("timer: "))
        self.assertEqual(command[1:7], [str(ORCH), "launch", str(self.spec), "--harness", "codex", "--resume"])
        self.assertIn("--run-resume=" + prompt, command)
        self.assertRegex(command[command.index("--request-id") + 1], r"^ao-[a-f0-9]{32}$")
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
        runtime = ("launch", self.spec, "--harness", "codex", "--resume", SESSION, "--run-resume=Continue.", "--no-probe")
        self.run_orch(*runtime, expected=3)

        home = self.root / "quota pool"
        rollout = self.rollout_file(home)
        row = ORCH.parents[3] / "tests" / "fixtures" / "golden" / "input" / "codex-sessions" / "2026" / "11" / "20"
        quota = next(row.glob(f"*{SESSION}.jsonl"))
        rollout.write_bytes(quota.read_bytes())
        self.assets.write_text(
            f"providers:\n  - id: codex\n    status: exhausted\n    exhausted_until: 2026-11-20T20:00:00Z\n"
            f"    probe: {{kind: codex, codex_home: '{home}'}}\n",
            encoding="utf-8",
        )
        runtime = runtime[:-1]  # Use the real local quota probe at wakeup.
        request = "ao-" + "a" * 32
        self.run_orch(*runtime, "--request-id", request, "--codex-profile", "example-profile", dispatched=True, rollout=rollout)
        self.assertEqual(self.log.read_text().splitlines()[:5],
                         [str(home), "exec", "--profile", "example-profile", "resume"])
        self.assertIn('service_tier="default"', self.log.read_text().splitlines())
        logged = json.loads((self.root / "ledger.jsonl").read_text())
        self.assertEqual(logged["dispatch"]["id"], request)
        self.assertEqual(logged["dispatch"]["binding"]["run"], "turn-example")
        self.assertEqual(logged["dispatch"]["status"], "match")
        self.assertEqual(logged["service_tier"], "default")
        self.log.unlink()
        self.assertIn("has an execution", self.run_orch(
            *runtime, "--request-id", request, "--codex-profile", "example-profile", expected=3
        )[-1])
        lines = quota.read_text().splitlines()
        terminal = json.loads(lines[-1])
        del terminal["payload"]["error"]
        terminal["timestamp"] = "2026-11-20T20:00:00Z"
        rollout.write_text("\n".join([*lines[:-1], json.dumps(terminal)]))
        self.assertIn("check the session's current status", self.run_orch(*runtime)[-1])

    def test_launch_with_default_tier_pins_override(self):
        self.assets.write_text("providers:\n  - id: codex\n    status: ok\n", encoding="utf-8")
        self.run_orch(*self.launch_args())
        payload = json.loads(self.payload.read_text())
        self.assertIn("SERVICE_TIER: default", payload["message"])
        command = shlex.split(payload["command"])
        rollout = self.rollout_file(Path(payload["codexHome"]))
        rollout.write_text(json.dumps({"type": "session_meta", "payload": {"id": SESSION}}) + "\n")
        self.run_orch(*command[2:], dispatched=True, rollout=rollout)
        actual = self.log.read_text().splitlines()
        self.assertEqual(actual[:4], [payload["codexHome"], "exec", "-C", str(self.repo)])
        self.assertIn('service_tier="default"', actual)
        self.assertEqual(actual.count("--"), 1)
        self.assertEqual(actual[-2], "Second line with $HOME and 100%.")
        entry = json.loads((self.root / "ledger.jsonl").read_text())
        self.assertEqual(entry["dispatch"]["binding"]["thread"], SESSION)
        self.assertEqual(entry["dispatch"]["status"], "match")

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
        payload = json.loads(self.payload.read_text())
        receipt = json.loads(Path(shlex.split(payload["command"])[-1]).read_text())
        self.assertEqual(receipt["inputs"]["codex_profile"], "other-account")
        self.spec.write_text(spec.replace("strategy: root", "strategy: worktree, base: main"))
        self.assertIn("existing_worktree", self.run_orch(*self.launch_args(), expected=1)[-1])
        self.assertFalse(self.payload.exists())


    def test_grant_expiring_during_idle_session_check_blocks_process_launch(self):
        expiry = "2026-11-20T22:00:00Z"
        self.assets.write_text(
            "providers:\n  - id: codex\n    service_tier: fast-when-approved\n"
            f'preferences: {{approved_fast: [{{target: codex, until: "{expiry}"}}]}}\n'
        )
        spec = importlib.util.spec_from_file_location("scheduled_attempt", ORCH.with_name("orch_core.py"))
        orch = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(orch)
        args = orch.build_parser().parse_args([
            "launch", str(self.spec), "--harness", "codex", "--assets", str(self.assets), "--resume", SESSION,
            "--run-resume=Continue.", "--no-probe",
        ])
        clock = [orch.get_now(NOW)]
        deadline = orch.get_now(expiry)

        def read_status(*argv):
            clock[0] = deadline
            return {SESSION: {"status": "idle", "last_run_outcome": "quota"}}, [], "open"

        home = self.root / "profile-home"
        rollout = self.rollout_file(home)
        rollout.write_text(json.dumps({"type": "session_meta", "payload": {"id": SESSION}}) + "\n")
        run = orch.subprocess.run

        def refuse_codex(argv, *args, **kwargs):
            self.assertNotEqual(argv[0], "codex", "the expired paid grant reached the executor")
            return run(argv, *args, **kwargs)

        with patch.dict(os.environ, CODEX_HOME=str(home)), patch.object(orch, "get_now", side_effect=lambda *_: clock[0]), \
                patch.object(orch, "_adapt_listings", side_effect=read_status), \
                patch.object(orch.subprocess, "run", side_effect=refuse_codex):
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                self.assertEqual(orch.launch_cmd(args), 3)
        self.assertIn("prepare a new receipt", stdout.getvalue().splitlines()[-1])
        receipt = next((self.root / "dispatch").glob("*.json"))
        self.assertEqual(json.loads(receipt.read_text())["requested"]["tier"], "fast")
        self.assertIsNone(json.loads(receipt.read_text())["authorization"])
        self.assertFalse((self.root / "ledger.jsonl").exists())
