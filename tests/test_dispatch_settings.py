"""Replay receipt authorization and read-back, including interleaved ledger revisions."""

from contextlib import redirect_stdout
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests._isolation import isolate_module as setUpModule, run_cli

ROOT = Path(__file__).resolve().parents[1]
ORCH = ROOT / "skills/agent-orchestration/scripts/orch.py"
CATALOG = ROOT / "tests/fixtures/behaviour/inputs/catalog.yaml"
NOW = "2026-11-20T21:00:00Z"
EXPIRY = "2026-11-20T22:00:00Z"
SETTINGS = {"instance": "pool-a", "model": "engine-a", "effort": "high", "tier": "default"}
EXECUTION = {"threadId": "thread-a", "taskId": "task-a", "runId": "run-a"}


class DispatchSettings(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.assets = self.directory / "assets.yaml"
        self.catalog = self.directory / "catalog.yaml"
        self.catalog.write_text(CATALOG.read_text())
        self.ledger = self.directory / "ledger.jsonl"
        self.receipt = self.directory / "receipt.json"
        self.evidence = self.directory / "evidence.json"
        self.assets.write_text("providers: [{id: pool-a}]\n")

    def cli(self, *argv, harness=None, now=NOW, want=0):
        flags = ["--harness", harness] if harness else []
        result = run_cli(ORCH, *flags, *argv, "--assets", self.assets,
                         "--now", now, cwd=self.directory, capture_output=True, text=True)
        self.assertEqual(result.returncode, want, result.stdout + result.stderr)
        return result.stdout.rstrip()

    def select(self, *flags, available="pool-a:engine-a", harness="example", operation="dispatch", **kwargs):
        destination = ("--destination", EXECUTION["threadId"]) if operation != "dispatch" else ()
        return self.cli("select", "--ref", "item-a", "--available", available, "--complexity", "standard",
                        "--risk", "low", "--catalog", self.catalog, "--ledger", self.ledger, "--receipt", self.receipt,
                        "--operation", operation, *destination, *flags, harness=harness, **kwargs)

    def write_evidence(self, settings, metadata, *, observed):
        receipt = json.loads(self.receipt.read_text())
        scope = {}
        if receipt["destination"]:
            scope["destination"] = receipt["destination"]
            if receipt["operation"] != "dispatch":
                scope["threadId"] = receipt["destination"]
        capture = {"requestId": receipt["id"], "settings": settings, **scope,
                   **(EXECUTION if observed else {}), **metadata}
        self.evidence.write_text(json.dumps(capture))

    def preflight(self, settings=SETTINGS, *flags, metadata=None, **kwargs):
        self.write_evidence(settings, metadata or {}, observed=False)
        return self.cli("select", "--receipt", self.receipt, "--before-dispatch", self.evidence, *flags, **kwargs)

    def log(self, settings=SETTINGS, *, metadata=None, **kwargs):
        self.write_evidence(settings, metadata or {}, observed=True)
        return self.cli("log", "--receipt", self.receipt, "--read-back", self.evidence, **kwargs)

    def rows(self):
        return [json.loads(line) for line in self.ledger.read_text().splitlines()]

    def test_late_execution_overrides_config_and_correction_stays_one_attempt(self):
        self.assertIn("--before-dispatch", self.select())
        self.assertIn("action: dispatch pool-a", self.preflight())
        self.assertIn("pending read-back", self.log({}, want=3))
        self.assertIn("action: continue", self.log())
        self.cli("log", "--ref", "item-a", "--outcome", "ok", "--ledger", self.ledger)
        wrong = {**SETTINGS, "executedModel": "engine-b"}
        self.assertIn("reconfigure model", self.log(wrong, want=3))
        self.assertIn("reconfigure model", self.log({}, want=3))
        revision = self.rows()[-1]["dispatch"]["observation"]
        self.assertIn("continue", self.log(metadata={"afterObservation": revision}))
        self.assertIn("continue", self.log(wrong))  # Replay of the earlier executed capture.
        observations = [row["dispatch"] for row in self.rows() if row["event"] == "select"]
        self.assertEqual([row["status"] for row in observations], ["pending", "match", "mismatch", "match"])
        self.assertEqual(len({row["id"] for row in observations}), 1)
        by_model = self.cli("history", "--role", "implementer", "--by", "model,effort", "--ledger", self.ledger,
                            "--catalog", self.catalog)
        self.assertIn("engine-b@high", by_model)
        self.assertNotIn("engine-a", by_model)
        self.assertEqual(observations[-1]["observed"]["model"], "engine-a")
        self.assertEqual(observations[-1]["execution"]["model"], "engine-b")
        self.assertIn("1 combination(s)", by_model)
        self.assertIn("rework 0%", by_model)

    def test_persisted_mismatch_is_authoritative_after_report_interruption(self):
        self.select()
        self.preflight()
        self.write_evidence({**SETTINGS, "executedModel": "engine-b"}, {}, observed=True)
        spec = importlib.util.spec_from_file_location("dispatch_fault", ORCH.with_name("orch_core.py"))
        orch = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(orch)
        args = orch.build_parser().parse_args(["log", "--receipt", str(self.receipt), "--read-back", str(self.evidence)])
        append = orch._append_ledger

        def record_then_interrupt(*argv):
            append(*argv)
            raise OSError("interrupted after append")

        with patch("os.getcwd", return_value=str(self.directory)), patch.object(orch, "_append_ledger", record_then_interrupt):
            with redirect_stdout(io.StringIO()):
                self.assertEqual(orch.log_cmd(args), 1)
        self.assertIn("reconfigure model", self.log({}, want=3))
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.rows()[0]["dispatch"]["observation"], 1)

    def test_exact_harness_route_is_separate_from_pool_and_catalog_model(self):
        self.assets.write_text(
            "providers: [{id: pool-a, aliases: [instance-a, instance-b]}]\n"
        )
        self.select(available="instance-a:vendor-a/engine-a")
        receipt = json.loads(self.receipt.read_text())
        self.assertEqual(receipt["requested"], {**SETTINGS, "instance": "instance-a", "model": "vendor-a/engine-a",
                                                "pool": "pool-a", "catalog_model": "engine-a"})
        selected = {**SETTINGS, "instance": "instance-a", "model": "vendor-a/engine-a"}
        self.assertIn("instance differs", self.preflight({**selected, "instance": "instance-b"}, want=3))
        self.assertIn("model differs", self.preflight({**selected, "model": "vendor-b/engine-a"}, want=3))
        self.preflight(selected)
        self.assertIn("reconfigure instance, model", self.log(
            {**selected, "instance": "instance-b", "executedModel": "vendor-b/engine-a"}, want=3))

    def test_paid_tier_must_be_known_and_executed_service_tier_takes_precedence(self):
        self.catalog.write_text(self.catalog.read_text().replace(
            "version: 1\n", "version: 1\nquirks: {pool-a: {t3_tier_option: speed}}\n",
        ))
        self.select()
        settings = {**SETTINGS, "tier": None}
        self.assertIn("tier unverified", self.preflight(settings, want=3))
        self.preflight(SETTINGS)
        result = self.log({**settings, "options": [{"id": "speed", "value": "default"}],
                           "effectiveServiceTier": "priority"}, want=3)
        self.assertIn("reconfigure tier", result)
        self.assertEqual(self.rows()[-1]["service_tier"], "fast")

    def test_tier_alias_and_verified_inheritance(self):
        self.catalog.write_text(self.catalog.read_text().replace(
            "version: 1\n", "version: 1\nquirks: {pool-a: {t3_tier_option: speed, standard_service_tiers: [default, priority]}}\n",
        ))
        self.assets.write_text("providers: [{id: pool-a, effort_key: workLevel}]\n")
        self.select()
        parent = {"instance": "pool-a", "model": "engine-a", "options": {"workLevel": "HIGH", "speed": "priority"}}
        evidence = {"inherit": list(SETTINGS), "parent": {"settings": parent, "verified": False}}
        self.assertIn("tier unverified", self.preflight({}, metadata=evidence, want=3))
        evidence["parent"]["verified"] = True
        self.preflight({}, metadata=evidence)
        self.assertIn("continue", self.log({**SETTINGS, "tier": None, "effectiveServiceTier": "priority"}))
        self.assertEqual(self.rows()[-1]["dispatch"]["observed"], SETTINGS)

    def test_expiry_revokes_preflight_on_dispatch_and_resume(self):
        self.catalog.write_text(self.catalog.read_text().replace(
            "version: 1\n", "version: 1\nquirks: {pool-a: {t3_tier_option: speed}}\n",
        ))
        self.assets.write_text(
            "providers: [{id: pool-a, service_tier: fast-when-approved}]\n"
            f'preferences: {{approved_fast: [{{target: pool-a, until: "{EXPIRY}"}}]}}\n'
        )
        for operation in ("dispatch", "resume"):
            with self.subTest(operation=operation):
                self.receipt = self.directory / f"{operation}.json"
                self.select(operation=operation)
                settings = {**SETTINGS, "tier": "fast"}
                self.assertIn(f"action: {operation}", self.preflight(settings))
                self.assertIn("prepare a new receipt", self.preflight(settings, now=EXPIRY, want=3))
                self.assertIn("repeat preflight", self.log(settings, now=EXPIRY, want=3))
                self.assertIsNone(json.loads(self.receipt.read_text())["authorization"])
        self.assertFalse(self.ledger.exists())

    def test_backstop_holds_for_disappearing_config_or_offers(self):
        path = self.directory / "offers.txt"
        path.write_text("pool-a:engine-a\n")
        self.select(available=f"@{path}")
        self.preflight()
        path.write_text("pool-a:engine-b\n")
        self.assertIn("selection or destination changed", self.preflight(want=3))
        self.assertIn("repeat preflight", self.log(want=3))
        path.write_text("pool-a:engine-a\n")
        self.assets.unlink()
        self.assertIn("restore the configured state", self.preflight(want=1))

    def test_invalid_evidence_cannot_reuse_a_previous_authorization(self):
        self.select()
        self.preflight()
        self.evidence.write_text("[")
        self.assertIn("repair the receipt", self.cli(
            "select", "--receipt", self.receipt, "--before-dispatch", self.evidence, want=1))
        self.assertIn("repeat preflight", self.log(want=3))
        self.assertIn("instance must be", self.preflight({**SETTINGS, "instance": "bad:pool"}, want=1))
        self.assertIn("outgoing request ID", self.preflight(metadata={"requestId": "another-request"}, want=1))

    def test_readback_binds_request_destination_and_later_execution_ids(self):
        self.select(operation="resume")
        self.assertIn("outgoing thread", self.preflight(metadata={"threadId": "wrong-thread"}, want=1))
        self.preflight()
        self.assertIn("read-back request ID", self.log(metadata={"requestId": "other-request"}, want=1))
        self.assertIn("read-back destination", self.log(metadata={"destination": "other-thread"}, want=1))
        self.assertIn("read-back thread", self.log(metadata={"threadId": "other-thread"}, want=1))
        self.assertIn("pending", self.log({}, want=3))
        self.assertIn("read-back run", self.log(metadata={"runId": "other-run"}, want=1))
        self.assertIn("read-back task", self.log(metadata={"taskId": "other-task"}, want=1))
        self.assertIn("continue", self.log())

    def test_metered_and_emergency_spend_are_rechecked(self):
        self.select(operation="resume")
        self.assets.write_text("providers: [{id: pool-a, pay_per_use: true}]\n")
        stopped = self.preflight(want=3)
        self.assertIn("no usable model", stopped)
        self.assets.write_text("providers: [{id: pool-a, pay_per_use: true}]\npreferences: {pay_per_use: ask}\n")
        self.assertIn("ask", self.preflight(want=3))

        self.receipt = self.directory / "emergency.json"
        self.catalog.write_text(self.catalog.read_text().replace("cost: normal", "cost: emergency", 1))
        self.assets.write_text(
            f'preferences: {{approved_emergency: [{{target: "pool-a:*", until: "{EXPIRY}"}}]}}\n'
        )
        self.select()
        self.preflight()
        self.assertIn("ask", self.preflight(now=EXPIRY, want=3))

    def test_same_tuple_carries_current_provisional_obligation_to_log_and_followups(self):
        self.select("--ui")
        self.assets.write_text("providers:\n  - id: pool-a\n  - id: pool-b\n    status: exhausted\n"
                               "    exhausted_until: 2026-11-21T00:00:00Z\n")
        result = self.preflight(SETTINGS, "--available", "pool-a:engine-a,pool-b:engine-b")
        self.assertIn("provisional", result)
        self.log()
        self.assertTrue(self.rows()[-1]["provisional"])
        self.assertIn("kind: ui-review", self.assets.read_text())

    def test_phase_and_quality_switches_use_selected_effort_and_current_offers(self):
        self.catalog.write_text(self.catalog.read_text().replace("scores: {high: 65}", "scores: {medium: 50, high: 65}", 1))
        self.assets.write_text("providers: [{id: pool-a}]\npreferences: {orchestrator: {phase_effort: on, max_effort: high}}\n")
        self.select("--role", "orchestrator", "--coordination", "0", "--phase", "review", "--current",
                    "pool-a:engine-a@medium", operation="switch")
        self.assertIn("effort differs", self.preflight({**SETTINGS, "effort": "medium"}, want=3))
        self.assertIn("switch pool-a/engine-a @ high", self.preflight())
        self.log()

        self.receipt = self.directory / "escalation.json"
        self.cli("escalate", "--role", "implementer", "--receipt", self.receipt, "--destination", "thread-a", "--ref", "item-a",
                 "--available", "pool-a:engine-a", "--catalog", self.catalog, "--ledger", self.ledger,
                 "--cause", "rework", "--current", "pool-a:engine-a@medium", "--complexity", "standard", "--risk", "low")
        self.assertIn("switch the implementer in place", self.preflight())
        self.log()
        self.assertEqual(len([row for row in self.rows() if row["event"] == "escalate"]), 1)

    def test_unsupported_effort_remains_unknown_and_null_options_are_absent(self):
        self.select("--role", "orchestrator", "--coordination", "0")
        self.preflight({**SETTINGS, "options": None})
        self.assertIn("unsupported", self.log({**SETTINGS, "effort": None, "options": None},
                                             metadata={"unobservable": ["effort"]}))
        self.assertEqual(self.rows()[-1]["effective"], "pool-a:engine-a@unknown")
        self.assertIn("@ unknown", self.cli("history", "--role", "orchestrator", "--ledger", self.ledger))
        self.assertIn("@unknown", self.cli("history", "--role", "orchestrator", "--by", "model,effort",
                                           "--ledger", self.ledger, "--catalog", self.catalog))

    def test_inferred_harness_is_inherited_and_invalid_receipt_is_reported(self):
        discovery = self.directory / "discovery.json"
        discovery.write_text(json.dumps({"providers": [
            {"providerInstanceId": "pool-a", "canRunChildTask": True, "models": [{"id": "engine-a"}]}
        ]}))
        self.select(available=f"@{discovery}", harness=None, *("--destination", "project-a"))
        self.assertEqual(json.loads(self.receipt.read_text())["harness"], "t3")
        self.preflight()
        self.log()
        broken = json.loads(self.receipt.read_text())
        broken["authorization"] = True
        self.receipt.write_text(json.dumps(broken))
        self.assertIn("authorization must be a map", self.log(want=1))
