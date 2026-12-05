"""Exercise the owned Codex process boundary with a fake executor and an injected clock."""

import importlib.util
import json
import os
from pathlib import Path
import shlex
import tempfile
import unittest
from unittest.mock import Mock, patch

from tests._isolation import isolate_module as setUpModule, run_orch


SCRIPTS = Path(__file__).resolve().parents[1] / "skills/agent-orchestration/scripts"
ORCH = SCRIPTS / "orch.py"
MODULE = importlib.util.spec_from_file_location("codex_dispatch_test", SCRIPTS / "orch_core.py")
orch = importlib.util.module_from_spec(MODULE)
MODULE.loader.exec_module(orch)
NOW = "2026-11-20T21:00:00Z"
EXPIRY = "2026-11-20T22:00:00Z"
SESSION = "00000000-0000-4000-8000-000000000071"


class CodexDispatch(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="ao-native-test-")))
        self.home = self.root / "codex-home"
        (self.root / ".agents").mkdir()
        (self.root / ".agents/orchestration.md").write_text("- Repo-name: example\n")
        self.assets = self.root / "assets.yaml"
        self.spec = self.root / "task.launch.yaml"
        self.payload = self.root / "task.payload.json"
        self.ledger = self.root / "ledger.jsonl"
        self.clock = orch.get_now(NOW)
        self.spawn = self.enterContext(patch.object(orch, "_codex_spawn", side_effect=self.fake))
        self.enterContext(patch.object(orch, "_codex_clock", side_effect=lambda: self.clock))
        self.env = {**os.environ, "CODEX_HOME": str(self.home)}
        self.grant()
        self.set_spec()
        (self.root / "brief.md").write_text("Continue the existing work.\n")
        self.events = [
            {"type": "thread.started", "thread_id": SESSION}, {"type": "turn.started", "turn_id": "owned-turn"},
            {"type": "turn.completed", "turn_id": "owned-turn"},
        ]

    def grant(self, profile=None):
        probe = f"    probe: {{kind: codex, codex_profile: {profile}}}\n" if profile else ""
        self.assets.write_text(
            f'providers:\n  - id: codex\n    service_tier: fast-when-approved\n{probe}'
            f'preferences: {{approved_fast: [{{target: codex, until: "{EXPIRY}"}}]}}\n'
        )
        if profile:
            self.native_profile(profile)

    def native_profile(self, profile, config='model_provider = "openai"\n'):
        self.home.mkdir(exist_ok=True)
        path = self.home / (profile + ".config.toml")
        path.write_text(config)
        return path

    def set_spec(self, offers="[codex:gpt-6.2-sol]", rubric=0):
        self.spec.write_text(
            "role: implementer\nrepo: .\nbrief: brief.md\nworkspace: {strategy: root}\n"
            f"available: {offers}\n"
            f"rubric: {{size: {rubric}, uncertainty: {rubric}, deps: {rubric}, consequences: {rubric}, "
            "verification: 0, coordination: 0}\n"
        )

    def fake(self, argv, cwd, env, stream):
        self.assertEqual(cwd, str(self.root))
        self.assertEqual(env["CODEX_HOME"], str(self.home))
        self.assertEqual(argv[:2], ["codex", "exec"])
        stream.write("".join(json.dumps(event) + "\n" for event in self.events).encode())
        stream.flush()
        return Mock(wait=Mock(return_value=0))

    def cli(self, *args, expected=0, configured=True):
        flags = ["--assets", str(self.assets)] if configured else []
        status, output = run_orch(orch, str(ORCH), [*map(str, args), *flags], self.root, self.env)
        self.assertEqual(status, expected, output)
        return output

    def preview(self, *args, expected=0):
        self.cli("launch", self.spec, "--harness", "codex", "--no-probe", "--now", NOW, "--ref", "item-a",
                 *args, expected=expected)
        if expected == 0:
            return json.loads(self.payload.read_text())

    def send(self, payload, *args, expected=0):
        command = shlex.split(payload["command"])
        self.assertEqual(command[1:3], [str(ORCH), "launch"])
        return self.cli(*command[2:], *args, expected=expected, configured=False)

    def rows(self):
        return [json.loads(line) for line in self.ledger.read_text().splitlines()]

    def append(self, kind, **values):
        path = self.home / "sessions/2026/11/20" / f"rollout-2026-11-20T19-00-00-{SESSION}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as file:
            file.write(json.dumps({"type": kind, "timestamp": NOW, "payload": values}) + "\n")
        return path

    def event(self, kind, **values):
        return self.append("event_msg", type=kind, **values)

    def stopped_session(self, *, quota=False, profile=None):
        self.append("session_meta", id=SESSION, cwd=str(self.root), profile=profile)
        self.event("task_started", turn_id="previous")
        self.event("task_complete", turn_id="previous", error={"codex_error_info": "usage_limit_exceeded"} if quota else None)

    def reconcile(self, payload, *, expected=0):
        return self.cli("log", "--codex-request", payload["intent"]["id"], expected=expected)

    def test_preview_time_override_does_not_write_quota_or_change_real_probe(self):
        original = self.assets.read_bytes()
        with patch.object(orch, "_probe", return_value=0) as probe:
            self.cli("launch", self.spec, "--harness", "codex", "--now", NOW)
            probe.assert_not_called()
            self.assertEqual(self.assets.read_bytes(), original)
            payload = json.loads(self.payload.read_text())
            self.events = [
                {"type": "thread.started", "thread_id": SESSION}, {"type": "turn.started"}, {"type": "turn.completed"},
            ]
            self.send(payload, "--now", EXPIRY)
            probe.assert_called_once()
            self.assertIsNone(probe.call_args.args[0].now)
        self.assertIn('service_tier="fast"', self.spawn.call_args.args[0])

    def test_grant_expiring_during_durable_prepare_never_reaches_native_send(self):
        payload = self.preview()
        self.assertEqual("fast", payload["intent"]["target"]["service_tier"])
        append = orch._append_ledger

        def wait_for_disk(path, row, *args, **kwargs):
            append(path, row, *args, **kwargs)
            if row.get("phase") == "prepare":
                self.clock = orch.get_now(EXPIRY)

        with patch.object(orch, "_append_ledger", side_effect=wait_for_disk):
            self.assertIn("regenerate", self.send(payload, "--now", NOW, expected=3))
        self.spawn.assert_not_called()
        self.assertEqual(["prepare", "no-start"], [row["phase"] for row in self.rows()])

    def test_scheduled_resume_never_borrows_quota_from_another_profile(self):
        self.assets.write_text(
            f"providers:\n  - id: codex\n    probe: {{kind: codex, codex_home: '{self.home}'}}\n"
            f"  - id: codex-work\n    status: exhausted\n"
            f"    probe: {{kind: codex, codex_home: '{self.home}', codex_profile: work}}\n"
        )
        self.set_spec("[codex:gpt-6.2-sol, codex-work:gpt-6.2-sol]")
        self.native_profile("work")
        self.stopped_session(quota=True, profile="work")
        # A fresh, unpartitioned rate-limit sample in the shared home belongs to the other account.
        sampled = orch.get_now()
        day = self.home / "sessions" / sampled.strftime("%Y/%m/%d")
        day.mkdir(parents=True, exist_ok=True)
        (day / "rollout-other-account.jsonl").write_text(json.dumps({
            "type": "event_msg", "timestamp": sampled.isoformat(), "payload": {
                "type": "token_count", "rate_limits": {"primary": {
                    "used_percent": 1, "window_minutes": 300, "resets_at": sampled.timestamp() + 3600,
                }},
            },
        }) + "\n")
        rendered = self.cli("schedule-codex", "resume", "test-resume", "--spec", self.spec, "--session", SESSION,
                            "--codex-profile", "work", "--at", "2026-11-20T21:01:00Z", "--now", NOW, "--full")
        scheduled = shlex.split(rendered.splitlines()[0].removeprefix("runs: "))[2:]
        self.clock = orch.get_now("2026-11-20T21:02:00Z")
        self.spawn.side_effect = AssertionError("exhausted profile reached the Codex executor")
        output = self.cli(*scheduled, configured=False, expected=4)
        self.assertIn("action:", output)

        # An implicit default account can contribute those same unpartitioned samples.
        self.assets.write_text(
            f"providers:\n  - id: codex-work\n    status: exhausted\n"
            f"    probe: {{kind: codex, codex_home: '{self.home}', codex_profile: work}}\n"
        )
        self.cli(*scheduled, configured=False, expected=4)
        self.spawn.assert_not_called()

    def test_scheduled_send_binds_target_and_checks_grant_after_last_write(self):
        self.grant(profile="work")
        self.stopped_session(quota=True, profile="work")
        rendered = self.cli("schedule-codex", "resume", "test-resume", "--spec", self.spec, "--session", SESSION,
                            "--codex-profile", "work", "--ref", "quota-a", "--at", "2026-11-20T21:01:00Z",
                            "--now", NOW, "--full")
        scheduled = shlex.split(rendered.splitlines()[0].removeprefix("runs: "))[2:]
        self.assertIn("wait until", self.cli(*scheduled, "--now", EXPIRY, configured=False, expected=3))
        self.clock = orch.get_now("2026-11-20T21:02:00Z")
        self.assertIn("original directory", self.cli(*scheduled, "--codex-profile", "other",
                                                    configured=False, expected=3))
        append = orch._append_ledger

        def expire(path, row, *args, **kwargs):
            append(path, row, *args, **kwargs)
            if row.get("phase") == "prepare":
                self.clock = orch.get_now(EXPIRY)

        with patch.object(orch, "_append_ledger", side_effect=expire), patch.object(orch, "_probe", return_value=0):
            self.assertIn("regenerate", self.cli(*scheduled, "--now", NOW, configured=False, expected=3))
        self.spawn.assert_not_called()
        prepared, blocked = self.rows()
        self.assertEqual(prepared["operation"], "scheduled-resume")
        self.assertEqual(prepared["target"]["session"], SESSION)
        self.assertEqual(prepared["selection"]["ref"], "quota-a")
        self.assertEqual(blocked["phase"], "no-start")

    def test_scheduled_retry_names_an_orphaned_output_before_preparation(self):
        self.stopped_session(quota=True)
        rendered = self.cli("schedule-codex", "resume", "test-resume", "--spec", self.spec, "--session", SESSION,
                            "--at", "2026-11-20T21:01:00Z", "--now", NOW, "--full")
        scheduled = shlex.split(rendered.splitlines()[0].removeprefix("runs: "))[2:]
        self.clock = orch.get_now("2026-11-20T21:02:00Z")
        with patch.object(orch, "_append_ledger", side_effect=OSError("interrupted prepare")):
            self.cli(*scheduled, configured=False, expected=3)
        self.assertIn("orphaned Codex output", self.cli(*scheduled, configured=False, expected=3))
        self.spawn.assert_not_called()

    def test_late_hold_after_reservation_preserves_selector_action(self):
        payload = self.preview()
        append = orch._append_ledger

        def quota_changed(path, row, *args, **kwargs):
            append(path, row, *args, **kwargs)
            if row.get("phase") == "prepare":
                self.assets.write_text("providers: [{id: codex, policy: avoid}]\n")

        with patch.object(orch, "_append_ledger", side_effect=quota_changed):
            self.assertIn("action:", self.send(payload, expected=3))
        self.spawn.assert_not_called()
        self.assertEqual("no-start", self.rows()[-1]["phase"])

    def test_policy_change_during_last_session_read_invalidates_snapshot(self):
        self.stopped_session()
        payload = self.preview("--resume", SESSION)
        read_cursor = orch._codex_resume_cursor
        calls = 0

        def changed_policy(*args):
            nonlocal calls
            previous = read_cursor(*args)
            calls += 1
            if calls == 3:
                self.assets.write_text("providers: [{id: codex, policy: avoid}]\n")
            return previous

        with patch.object(orch, "_codex_resume_cursor", side_effect=changed_policy):
            self.assertIn("input files changed", self.send(payload, expected=3))
        self.spawn.assert_not_called()
        self.assertEqual("no-start", self.rows()[-1]["phase"])

    def test_launch_refuses_ambient_account_overrides(self):
        payload = self.preview()
        self.env["OPENAI_BASE_URL"] = "https://different-account.example"
        self.env["CODEX_API_KEY"] = "test-key"
        self.assertIn("ambient Codex account overrides", self.send(payload, expected=3))
        self.spawn.assert_not_called()

    def test_launch_cannot_apply_another_profiles_configuration(self):
        self.native_profile("work")
        self.preview("--codex-profile", "work", expected=1)
        self.assertFalse(self.payload.exists())
        self.spawn.assert_not_called()

    def test_receipt_pins_the_native_profile_and_its_environment_key(self):
        self.grant(profile="work")
        config = self.native_profile("work", 'model_provider = "custom"\n[model_providers.custom]\n'
                                     'env_key = "WORK_API_KEY"\nbase_url = "https://original.example"\n')
        self.env["WORK_API_KEY"] = "original"
        payload = self.preview()
        self.assertEqual("work", payload["intent"]["target"]["profile"])
        original = config.read_text()
        config.write_text(original.replace("original.example", "other.example"))
        self.assertIn("restore the original configuration", self.send(payload, expected=3))
        config.write_text(original)
        self.env["WORK_API_KEY"] = "different"
        self.assertIn("restore the original configuration", self.send(payload, expected=3))
        self.spawn.assert_not_called()

    def test_receipt_is_exact_and_revalidates_discovery_and_configured_pool(self):
        self.grant(profile="work")
        available = self.root / "offers.txt"
        available.write_text("codex:gpt-6.2-sol\n")
        payload = self.preview("--available", "@offers.txt", "--codex-profile", "work")
        self.assertIn("without launch or resume overrides", self.send(payload, "--resume", SESSION, expected=1))
        self.assertIn("without launch or resume overrides", self.send(payload, "--harness", "t3", expected=1))
        for change in ({"operation": "resume"}, {"target": None}, {"message": ["invalid"]}):
            self.payload.write_text(json.dumps({**payload, "intent": {**payload["intent"], **change}}))
            self.assertIn("valid launch spec", self.send(payload, expected=3))
        self.payload.write_text(json.dumps({**payload, "intent": {**payload["intent"], "message": "different"}}))
        self.assertIn("command from the current", self.send(payload, expected=3))
        self.payload.write_text(json.dumps(payload))
        available.write_text("codex:gpt-6-luna\n")
        self.assertIn("regenerate", self.send(payload, expected=3))
        available.write_text("codex:gpt-6.2-sol\n")
        self.assets.write_text("preferences: {}\n")
        self.assertIn("current account", self.send(payload, expected=3))
        self.spawn.assert_not_called()

    def test_resume_uses_exact_profile_and_waits_for_correlated_turn(self):
        self.grant(profile="work")
        self.stopped_session(profile="work")
        payload = self.preview("--resume", SESSION, "--codex-profile", "work")
        self.assertIn("exact Codex turn", self.send(payload, expected=3))
        argv = self.spawn.call_args.args[0]
        self.assertEqual(argv[:5], ["codex", "exec", "--profile", "work", "resume"])
        self.assertEqual(argv[-3:-1], ["--", SESSION])
        self.assertIn('service_tier="fast"', argv)
        self.assertEqual(["prepare", "started"], [row["phase"] for row in self.rows()])

        self.event("task_started", turn_id="other-turn")
        self.append("turn_context", turn_id="other-turn", model="wrong", effort="max")
        self.event("task_complete", turn_id="other-turn")
        self.assertIn("exact Codex turn", self.reconcile(payload, expected=3))
        self.event("task_started", turn_id="owned-turn")
        self.append("turn_context", turn_id="owned-turn", model="wrong", service_tier="default")
        self.event("task_complete", turn_id="owned-turn", executedModel="gpt-6-2-sol", effectiveServiceTier="priority")
        self.event("thread_settings_applied", thread_settings={"service_tier": "flex"})
        self.assertIn("unknown: provider, effort", self.reconcile(payload))
        selected = self.rows()[-1]
        self.assertEqual(selected["effective"], "unknown:gpt-6-2-sol@unknown")
        self.assertEqual(selected["codex_observation"]["settings"]["service_tier"], "priority")
        self.assertFalse(selected["mismatch"])
        self.assertIn("existing attempt", self.send(payload, expected=3))
        self.assertIn("@ unknown", self.cli("history", "--ref", "item-a"))
        self.assertIn("@unknown", self.cli("history", "--role", "implementer", "--by", "model,effort"))
        self.assertEqual(1, len([row for row in self.rows() if row["event"] == "select"]))

    def test_mismatch_survives_replay_receipts_and_missing_ledger_until_fresh_correction(self):
        self.assets.write_text("providers: [{id: codex}]\n")
        self.stopped_session()
        first = self.preview("--resume", SESSION)
        self.assertIn("exact Codex turn", self.send(first, expected=3))
        self.event("task_started", turn_id="owned-turn")
        self.append("turn_context", turn_id="owned-turn", model="wrong", service_tier="flex")
        self.event("task_complete", turn_id="owned-turn")
        # Settings present at the first read-back cannot be replayed as a repair.
        self.event("thread_settings_applied", thread_settings={"model": "gpt-6-2-sol"})
        self.assertIn("mismatch: model", self.reconcile(first, expected=3))
        original = self.rows()[-1]
        self.assertIn("verify fresh", self.reconcile(first, expected=3))
        second = self.preview("--resume", SESSION)
        self.assertIn("earlier Codex attempt", self.send(second, expected=3))
        saved = self.ledger.read_bytes()
        self.ledger.unlink()
        self.assertIn("restore the Codex dispatch ledger", self.send(second, expected=3))
        self.ledger.write_bytes(saved)
        self.event("thread_settings_applied", thread_settings={"model": "gpt-6-2-sol"})
        self.assertIn("verified Codex session", self.reconcile(first))
        self.assertIn("recorded Codex attempt", self.reconcile(first))
        self.assertIn("unknown: provider, model, effort, service_tier", self.finish_without_turn_id(second))
        selections = [row for row in self.rows() if row["event"] == "select"]
        self.assertEqual(selections[0], original)
        self.assertEqual(len(selections), 2)

    def finish_without_turn_id(self, payload):
        self.events = [
            {"type": "thread.started", "thread_id": SESSION}, {"type": "turn.started"}, {"type": "turn.completed"},
        ]
        return self.send(payload)

    def test_definite_no_start_and_exited_without_turn_release_resume(self):
        self.stopped_session()
        first = self.preview("--resume", SESSION)
        self.spawn.side_effect = FileNotFoundError("codex")
        self.assertIn("restore the Codex executable", self.send(first, expected=1))
        self.assertIn("did not start", self.reconcile(first))

        self.spawn.side_effect = self.fake
        second = self.preview("--resume", SESSION)
        self.events = [{"type": "thread.started", "thread_id": SESSION}]
        self.assertIn("exited before starting a turn", self.send(second, expected=3))
        self.assertIn("exited before starting a turn", self.reconcile(second))
        self.assertEqual([], [row for row in self.rows() if row["event"] == "select"])
        self.assertIn("use the recorded session ID", self.finish_without_turn_id(self.preview("--resume", SESSION)))

    def test_partial_turn_evidence_keeps_resume_on_hold(self):
        self.stopped_session()
        self.events = [{"type": "thread.started", "thread_id": SESSION}, {"type": "turn.started"}]
        self.assertIn("start unconfirmed", self.send(self.preview("--resume", SESSION), expected=3))
        self.assertIn("earlier Codex attempt", self.send(self.preview("--resume", SESSION), expected=3))
        self.spawn.assert_called_once()

    def test_unexpected_final_preflight_error_releases_resume(self):
        self.stopped_session()
        payload = self.preview("--resume", SESSION)
        evaluate = orch._eval_selection

        def fail_after_prepare(*args, **kwargs):
            if kwargs.get("ledger_rows") is not None:
                raise RuntimeError("unexpected preflight failure")
            return evaluate(*args, **kwargs)

        with patch.object(orch, "_eval_selection", side_effect=fail_after_prepare):
            with self.assertRaisesRegex(RuntimeError, "unexpected preflight failure"):
                self.send(payload)
        self.spawn.assert_not_called()
        self.assertIn("did not start", self.reconcile(payload))
        self.assertIn("use the recorded session ID", self.finish_without_turn_id(self.preview("--resume", SESSION)))

    def test_checkpoint_interruption_after_observation_recovers_single_attempt(self):
        self.stopped_session()
        payload = self.preview("--resume", SESSION)

        def completed(*args, **kwargs):
            self.event("task_started", turn_id="owned-turn")
            self.append("turn_context", turn_id="owned-turn", model="different")
            self.event("task_complete", turn_id="owned-turn")
            return self.fake(*args, **kwargs)

        atomic = orch._atomic_text

        def interrupted(path, contents, *args, **kwargs):
            if str(path).endswith(".orch-dispatch.json") and self.ledger.exists() and self.rows()[-1]["event"] == "select":
                raise OSError("interrupted checkpoint")
            return atomic(path, contents, *args, **kwargs)

        self.spawn.side_effect = completed
        with patch.object(orch, "_atomic_text", side_effect=interrupted):
            self.send(payload, expected=3)
        self.assertIn("verify fresh", self.reconcile(payload, expected=3))
        self.assertEqual(1, len([row for row in self.rows() if row["event"] == "select"]))
        self.assertIn("earlier Codex attempt", self.send(self.preview("--resume", SESSION), expected=3))

    def test_malformed_durable_records_hold_without_claiming_a_new_attempt(self):
        self.stopped_session()
        first = self.preview("--resume", SESSION)
        self.spawn.side_effect = FileNotFoundError("codex")
        self.send(first, expected=1)
        second = self.preview("--resume", SESSION)
        self.spawn.reset_mock()
        marker = self.home / ".orch-dispatch.json"
        saved = marker.read_bytes()
        for malformed in ("null", '{"ledger": []}', '{'):
            marker.write_text(malformed)
            self.send(second, expected=3)
        marker.write_bytes(saved)
        rows = self.rows()
        rows[0]["selection"] = {"ref": []}
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rows))
        self.assertIn("malformed Codex dispatch ledger", self.send(second, expected=3))
        self.spawn.assert_not_called()

    def test_stage_is_manual_and_provisional_dispatch_keeps_followup_and_ref(self):
        self.set_spec("[codex:gpt-6-luna, other:gpt-6.2-sol]", rubric=2)
        provider_rows = ("providers:\n  - id: codex\n  - id: other\n    status: exhausted\n"
                         "    exhausted_until: 2026-11-21T00:00:00Z\n")
        self.assets.write_text(provider_rows + "preferences: {tier_floors: {T4: 50}}\n")
        self.preview(expected=3)
        self.spawn.assert_not_called()
        self.assets.write_text(provider_rows + "preferences: {below_tier: proceed, tier_floors: {T4: 50}}\n")
        payload = self.preview()
        self.assertTrue(payload["intent"]["decision"]["provisional"])
        with patch.object(orch, "_codex_spawn", side_effect=FileNotFoundError("codex")):
            self.send(payload, expected=1)
        self.assertNotIn("item-a", self.assets.read_text())

        self.finish_without_turn_id(self.preview())
        self.assertIn("item-a", self.assets.read_text())
        self.assertTrue(self.rows()[-1]["provisional"])
        self.assertEqual(self.rows()[-1]["ref"], "item-a")
