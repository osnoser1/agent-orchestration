import json
import shlex
from pathlib import Path
import tempfile
import unittest

from tests._isolation import isolate_module, run_cli

setUpModule = isolate_module


ROOT = Path(__file__).resolve().parents[1]
ORCH = ROOT / "skills/agent-orchestration/scripts/orch.py"
NOW = "2026-11-20T21:00:00Z"
BEFORE = "2026-11-20T20:59:59Z"
MODEL = "gpt-6.2-sol"
EXPECTED = f"pool-a:{MODEL}@high"


class DispatchCheckTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.assets = self.root / "assets.yaml"
        self.ledger = self.root / "ledger.jsonl"

    def cli(self, *argv, data=None, want=0, now=NOW):
        result = run_cli(ORCH, *map(str, argv), "--assets", str(self.assets), "--now", now,
                         cwd=self.root, capture_output=True, text=True,
                         input=None if data is None else json.dumps(data))
        self.assertEqual(result.returncode, want, result.stdout + result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(result.stdout.count("action: "), 1, result.stdout)
        return result.stdout

    def check(self, expected=EXPECTED, *argv, **kwargs):
        return self.cli("dispatch-check", "--ref", "item-a", "--expected", expected, *argv, **kwargs)

    def rows(self):
        rows = (json.loads(line) for line in self.ledger.read_text().splitlines())
        return [row for row in rows if row["event"] != "gate"]

    def select_receipt(self, ref="api", run_id="selection-api", **kwargs):
        return self.cli("select", "--ref", ref, "--run-id", run_id, "--complexity", "hard", "--risk", "medium",
                        "--available", "pool-b:engine-b", "--catalog", self.catalog, **kwargs)

    def bind_receipt(self, run_id="selection-api", **kwargs):
        return self.cli("dispatch-check", "--selection", run_id, "--ref", "api", "--harness", "t3",
                        "--catalog", self.catalog, "--observed", "-", **kwargs)

    def receipt_fixture(self):
        inputs = ROOT / "tests/fixtures/behaviour/inputs"
        self.catalog = inputs / "catalog.yaml"
        return json.loads((inputs / "dispatch-observation.json").read_text())

    def test_bound_implementer_selection_recovers_with_a_fresh_reviewer(self):
        observation = self.receipt_fixture()
        self.select_receipt()
        self.bind_receipt(data=observation)
        out = self.cli("review-round", "--ref", "api", "--selection", "selection-api",
                       "--catalog", self.catalog, "--available", "pool-a:engine-z", want=1)
        self.assertIn("run orch.py select --role reviewer", out)
        self.assertNotIn("--selection", out)
        self.assertNotIn(" None", out)
        retry = shlex.split(out.split("run orch.py ", 1)[1])
        self.assertEqual(retry[retry.index("--run-id") + 1], "auto")
        self.assertIn("dispatch reviewer", self.cli(*retry))
        self.assertNotEqual(self.rows()[-1]["run_id"], "selection-api")

    def test_unbound_reviewer_retry_omits_absent_fields_and_uses_cli_ref(self):
        self.receipt_fixture()
        self.cli("select", "--role", "reviewer", "--run-id", "unbound", "--implementer", "engine-a",
                 "--risk", "medium", "--complexity", "hard", "--available", "pool-b:engine-b",
                 "--catalog", self.catalog)
        out = self.cli("review-round", "--ref", "api", "--selection", "unbound", "--catalog", self.catalog, want=1)
        self.assertIn("run orch.py dispatch-check", out)
        self.assertIn("then run orch.py review-round", out)
        self.assertEqual(out.count("--ref api"), 2)
        for token in (" None", "--base", "--head"):
            self.assertNotIn(token, out)

    def test_unknown_repo_requires_a_name_before_writing_a_receipt(self):
        observation = self.receipt_fixture()
        self.root = self.root / "work-0123abcd"
        self.root.mkdir()
        self.assertIn("--repo", self.select_receipt(want=1))
        self.assertFalse(self.ledger.exists() and any(row["event"] == "select-receipt" for row in self.rows()))
        self.cli("select", "--repo", "example", "--ref", "api", "--run-id", "selection-api",
                 "--complexity", "hard", "--risk", "medium", "--available", "pool-b:engine-b", "--catalog", self.catalog)
        self.assertIn("dispatch verified", self.bind_receipt(data=observation))

    def test_unconfirmed_receipts_do_not_consume_capacity(self):
        observation = self.receipt_fixture()
        self.assets.write_text("providers: [{id: pool-b, max_concurrent: 1}]\n")
        self.assertIn("bind its run with orch.py dispatch-check --selection selection-api", self.select_receipt())
        self.assertIn("action: dispatch ", self.select_receipt("other", "selection-other"))
        self.assertIn("dispatch-check: ok", self.bind_receipt(data=observation))
        self.assertIn("instance pool-b at cap 1/1", self.select_receipt("third", "selection-third"))
        self.assertEqual([row["event"] for row in self.rows()], ["select-receipt", "select-receipt", "select", "dispatch-check"])

    def test_unverified_dispatch_holds_capacity_using_the_selected_rung(self):
        observation = self.receipt_fixture()
        self.assets.write_text("providers: [{id: pool-b, max_concurrent: 1}]\n")
        self.select_receipt()
        self.assertIn("dispatch-check: unverified",
                      self.bind_receipt(data={"runId": observation["runId"], "childThreadId": observation["childThreadId"]}))
        binding = self.rows()[1]
        self.assertIs(binding["verified"], False)
        self.assertEqual(binding["requested"], "pool-b:engine-b@high")
        self.assertEqual((binding["provider"], binding["model"], binding["effort"], binding["worker_run"]),
                         ("pool-b", "engine-b", "high", "run-api"))
        self.assertNotIn("effective", binding)
        self.assertIn("instance pool-b at cap 1/1", self.select_receipt("other", "selection-other"))
        audit = self.cli("ledger-check", now="2026-11-22T21:00:00Z")
        self.assertNotIn("orphan selection receipt", audit)

    def test_dispatch_with_verification_off_holds_capacity(self):
        self.receipt_fixture()
        self.assets.write_text("preferences: {dispatch: {verify: off}}\n"
                               "providers: [{id: pool-b, max_concurrent: 1}]\n")
        self.select_receipt()
        out = self.cli("dispatch-check", "--selection", "selection-api", "--ref", "api", "--worker-run", "run-api")
        self.assertIn("dispatch-check: off", out)
        binding = self.rows()[1]
        self.assertIs(binding["verified"], False)
        self.assertEqual(binding["worker_run"], "run-api")
        self.assertIn("instance pool-b at cap 1/1", self.select_receipt("other", "selection-other"))
        audit = self.cli("ledger-check", now="2026-11-22T21:00:00Z")
        self.assertNotIn("orphan selection receipt", audit)

    def test_run_id_cannot_reuse_an_existing_selection_or_dispatch_check(self):
        self.receipt_fixture()
        self.select_receipt()
        with self.ledger.open("a") as ledger:
            for event in ("select", "dispatch-check"):
                ledger.write(json.dumps({"event": event, "run_id": event}) + "\n")
        for run_id in ("selection-api", "select", "dispatch-check"):
            with self.subTest(run_id=run_id):
                self.assertIn("this ID already exists in the ledger", self.select_receipt(run_id=run_id, want=1))
        self.assertEqual(len(self.rows()), 3)

    def test_late_executed_model_is_recorded_on_the_verified_dispatch(self):
        observation = self.receipt_fixture()
        observation.pop("executedModel")
        self.select_receipt()
        self.bind_receipt(data=observation)
        self.bind_receipt(data={**observation, "executedModel": "engine-b-20261120"})
        rows = self.rows()
        self.assertEqual([row["event"] for row in rows], ["select-receipt", "select", "dispatch-check", "dispatch-check"])
        self.assertNotIn("executed_model", rows[1])
        self.assertEqual(rows[-1]["executed_model"], "engine-b-20261120")
        self.assertEqual(rows[-1]["run_id"], rows[1]["worker_run"])

    def test_item_binds_a_selection_and_records_its_observed_run(self):
        observation = self.receipt_fixture()
        plan = self.root / "receipt-plan.md"
        plan.write_text("## Current state\n- Owner thread: owner-a\n\n"
                        "| ID | Item | State | Needs owner |\n|---|---|---|---|\n"
                        "| api | Work | pending | no |\n")
        self.select_receipt()
        dispatch = ("item", plan, "api", "--dispatch", "implementation")
        self.cli(*dispatch)
        record = (*dispatch, "--thread", "worker-api", "--thread-harness", "t3", "--selection", "selection-api",
                  "--observed", "-", "--catalog", self.catalog)
        plan_before = plan.read_text()
        assignment_path = plan.with_suffix(".md.dispatch.json")
        assignment_before = assignment_path.read_text()
        lock = self.ledger.with_suffix(".jsonl.lock")
        lock.unlink()
        lock.mkdir()
        self.assertIn("restore ledger write access and rerun the same item --dispatch command",
                      self.cli(*record, data=observation, want=1))
        self.assertEqual(plan.read_text(), plan_before)
        self.assertEqual(assignment_path.read_text(), assignment_before)
        self.assertEqual([row["event"] for row in self.rows()], ["select-receipt"])
        lock.rmdir()
        self.assertIn("dispatch-check: ok", self.cli(*record, data=observation))
        assignment = json.loads(assignment_path.read_text())
        self.assertEqual(next(iter(assignment.values()))["run"], "run-api")
        self.assertEqual(self.rows()[1]["worker_run"], "run-api")
        self.assertEqual(self.rows()[1]["worker"], "worker-api")
        self.assertIs(self.rows()[1]["verified"], True)

    def test_item_cannot_reuse_an_unscoped_receipt_bound_to_another_item(self):
        observation = self.receipt_fixture()
        plan = self.root / "two-items.md"
        plan.write_text("## Current state\n- Owner thread: owner-a\n\n"
                        "| ID | Item | State | Needs owner |\n|---|---|---|---|\n"
                        "| api | API | pending | no |\n| web | Web | pending | no |\n")
        self.cli("select", "--run-id", "selection-api", "--complexity", "hard", "--risk", "medium",
                 "--available", "pool-b:engine-b", "--catalog", self.catalog)
        api = ("item", plan, "api", "--dispatch", "implementation")
        web = ("item", plan, "web", "--dispatch", "implementation")
        self.cli(*api)
        self.cli(*web)
        bind = ("--thread", "worker-api", "--thread-harness", "t3", "--selection", "selection-api",
                "--observed", "-", "--catalog", self.catalog)
        self.assertIn("dispatch-check: ok", self.cli(*api, *bind, data=observation))
        paths = (plan, plan.with_suffix(".md.dispatch.json"), self.ledger)
        state = [path.read_bytes() for path in paths]
        self.assertIn("receipt already bound", self.cli(*web, *bind, data=observation, want=1))
        self.assertEqual([path.read_bytes() for path in paths], state)

    def test_receipt_expires_at_configured_ttl(self):
        observation = self.receipt_fixture()
        self.assets.write_text("preferences: {selection: {receipt_ttl_hours: 2}}\n")
        self.select_receipt(now="2026-11-20T19:00:00Z")
        output = self.bind_receipt(data=observation, want=1)
        self.assertIn("receipt expired", output)
        self.assertEqual([row["event"] for row in self.rows()], ["select-receipt"])

    def test_ledger_check_flags_expired_orphan_duplicate_and_invalid_receipts(self):
        self.receipt_fixture()
        self.select_receipt(now="2026-11-19T20:00:00Z")
        self.select_receipt("pending", "pending")
        old, fresh = self.rows()
        with self.ledger.open("a") as ledger:
            ledger.write(json.dumps(old) + "\n")
            ledger.write(json.dumps({**fresh, "run_id": "broken", "score_breakdown": []}) + "\n")
            ledger.write(json.dumps({**fresh, "event": "select", "run_id": "missing", "worker_run": "turn"}) + "\n")
        output = self.cli("ledger-check")
        self.assertIn("row 1: orphan selection receipt", output)
        self.assertIn("row 3: duplicate selection receipt", output)
        self.assertIn("row 4: invalid selection receipt", output)
        self.assertIn("row 5: invalid selection binding or receipt ordering", output)
        self.assertNotIn("row 2: orphan selection receipt", output)

    def test_verification_binds_once_and_preserves_the_raw_executed_model(self):
        observation = {**self.receipt_fixture(), "executedModel": "engine-b-20261120"}
        self.select_receipt()
        self.bind_receipt(data=observation)
        self.bind_receipt(data=observation)
        bindings = [row for row in self.rows() if row["event"] == "select"]
        self.assertEqual(len(bindings), 1)
        row = bindings[0]
        self.assertEqual((row["run_id"], row["worker_run"], row["worker"]),
                         ("selection-api", "run-api", "worker-api"))
        self.assertEqual((row["model"], row["executed_model"]), ("engine-b", "engine-b-20261120"))
        self.assertIn("use an observation for the recorded worker and run",
                      self.bind_receipt(data={**observation, "runId": "different"}, want=1))

    def test_exploratory_selection_writes_no_ledger_and_auto_ids_are_distinct(self):
        self.receipt_fixture()
        self.cli("select", "--complexity", "hard", "--risk", "medium",
                 "--available", "pool-b:engine-b", "--catalog", self.catalog)
        self.assertFalse(self.ledger.exists())
        for _ in range(2):
            self.select_receipt(run_id="auto")
        self.assertEqual(len({row["run_id"] for row in self.rows()}), 2)

    def test_granted_tier_is_a_ceiling(self):
        (self.root / "catalog.local.yaml").write_text(
            "models: [{id: gpt-6-2-sol, family: openai, service_tiers: [default, fast, ultrafast]}]\n")
        flags = ("--provider", "pool-a", "--model", MODEL, "--effort", "high", "--service-tier")
        for tier in ("ultrafast", "fast"):
            self.assets.write_text(f"preferences: {{approved_fast: [{{target: pool-a, tier: {tier}}}]}}\n"
                                   "providers:\n  - id: pool-a\n    probe: {kind: codex}\n    service_tier: fast-when-approved\n")
            for observed in ("default", "priority", "ultrafast"):
                denied = observed == "ultrafast" and tier == "fast"
                out = self.check(f"{EXPECTED},{tier}", *flags, observed, want=3 if denied else 0)
                self.assertIn("approved_fast" if denied else "dispatch-check: ok", out)

    def test_legacy_fast_grant_accepts_default_and_standard_flex(self):
        self.assets.write_text("preferences: {approved_fast: [pool-a]}\n"
                               "providers:\n  - id: pool-a\n    probe: {kind: codex}\n    service_tier: fast-when-approved\n")
        for tier in ("default", "flex"):
            out = self.check(f"{EXPECTED},fast", "--provider", "pool-a", "--model", MODEL,
                             "--effort", "high", "--service-tier", tier)
            self.assertIn("dispatch-check: ok", out)

    def test_avoided_group_rejects_dispatch(self):
        self.assets.write_text("providers:\n  - id: pool-a\n    groups: [{name: blocked, models: [gpt-6-2-sol], policy: avoid}]\n")
        out = self.check(EXPECTED, "--provider", "pool-a", "--model", MODEL, "--effort", "high", want=3)
        self.assertIn("provider_policy", out)

    def test_matches_flags_and_select_ledger_receipt(self):
        flags = ("--provider", "pool-a", "--model", "gpt-6-2-sol", "--effort", "HIGH",
                 "--service-tier", "standard")
        self.assertIn("dispatch-check: ok", self.check(EXPECTED, *flags))
        self.assertEqual(self.rows()[-1]["result"], "ok")
        log = run_cli(ORCH, "log", "--assets", self.assets, "--now", NOW, "--event", "select",
                     "--ref", "item-a", "--complexity", "standard", "--risk", "low",
                     "--provider", "pool-a", "--model", MODEL, "--effort", "high", cwd=self.root,
                     capture_output=True, text=True)
        self.assertEqual(log.returncode, 0, log.stdout + log.stderr)
        receipt_file = self.root / "receipt.json"
        receipt_file.write_text(json.dumps(self.rows()[-1]))
        self.assertIn("dispatch-check: ok", self.check(f"@{receipt_file}", *flags))

    def test_conditional_grant_requires_matching_dispatch_context(self):
        self.assets.write_text(
            "preferences: {approved_fast: [{target: pool-a, when: {role: [implementer], risk: [high]}}]}\n"
            "providers:\n  - id: pool-a\n    probe: {kind: codex}\n    service_tier: fast-when-approved\n")
        expected = f"{EXPECTED},fast"
        flags = ("--provider", "pool-a", "--model", MODEL, "--effort", "high", "--service-tier", "fast")
        self.assertIn("approved_fast", self.check(expected, *flags, want=3))
        self.assertIn("dispatch-check: ok", self.check(expected, *flags, "--role", "implementer", "--risk", "high"))
        receipt_file = self.root / "receipt.json"
        receipt_file.write_text(json.dumps({"event": "select", "requested": EXPECTED, "service_tier": "fast",
                                           "role": "implementer", "complexity": "hard", "risk": "high"}))
        self.assertIn("dispatch-check: ok", self.check(f"@{receipt_file}", *flags, "--risk", "high"))
        out = self.check(f"@{receipt_file}", *flags, "--risk", "medium", want=1)
        self.assertIn("--risk 'medium'", out)
        self.assertIn("receipt risk 'high'", out)

    def test_t3_fixture_uses_executed_model_and_redacts_readback(self):
        fixture = json.loads((ROOT / "tests/fixtures/conformance/t3.json").read_text())
        catalog = self.root / "catalog.yaml"
        catalog.write_text("models: [{id: engine-a, family: example}, {id: engine-b, family: example}]\n")
        raw = {**fixture["dispatch"], "options": [*fixture["dispatch"]["options"], {"id": "fastMode", "value": False}]}
        args = ("--harness", "t3", "dispatch-check", "--ref", "item-a", "--expected", "pool-a:engine-a@high",
                "--observed", "-", "--catalog", catalog)
        self.assertIn("dispatch-check: ok", self.cli(*args, data={"structuredContent": raw}))
        raw.update(executedModel=fixture["effective"]["executedModel"], effectiveServiceTier="priority",
                   options={"effort": "low"}, prompt="PRIVATE payload", providerInstanceId="pool-b")
        out = self.cli(*args, data=raw, want=3)
        self.assertIn('action: call task_cancel {"taskId":"task-a"}', out)
        row = self.rows()[-1]
        self.assertEqual(row["event"], "dispatch-check")
        self.assertEqual(row["result"], "mismatch")
        self.assertEqual(row["mismatches"], ["provider", "model", "effort", "service_tier", "approved_fast"])
        for value in ("engine-b", "PRIVATE payload", "pool-b", "task-a", "worker-a"):
            self.assertNotIn(value, json.dumps(row))

    def test_live_grants_expire_at_their_deadline(self):
        self.assets.write_text(
            f"preferences:\n  approved_fast: [{{target: pool-a, until: {NOW}}}]\n"
            f"  approved_emergency: [{{target: gpt-6-2-sol@max, until: {NOW}}}]\n"
            "providers:\n  - id: pool-a\n    probe: {kind: codex}\n    service_tier: fast-when-approved\n")
        expected = f"pool-a:{MODEL}@max,fast"
        flags = ("--provider", "pool-a", "--model", MODEL, "--effort", "max", "--service-tier", "priority")
        self.assertIn("dispatch-check: ok", self.check(expected, *flags, now=BEFORE))
        self.check(expected, *flags, want=3)
        self.assertEqual(self.rows()[-1]["mismatches"], ["approved_emergency", "approved_fast"])
        self.check(expected, want=3)
        self.assertEqual(self.rows()[-1]["result"], "mismatch")

    def test_escalation_requires_an_explicit_emergency_route_and_binds_the_grant_context(self):
        catalog = self.root / "catalog.yaml"
        catalog.write_text(
            "emergency_efforts: [high]\nmodels:\n"
            "  - {id: engine-a, name: Engine A, family: example, rating: rated, cost: normal, scores: {medium: 55, high: 65}}\n")
        grant = "preferences:\n  approved_emergency: [{target: engine-a@high, when: {role: [implementer]}}]\n"
        self.assets.write_text(grant)
        args = ("escalate", "--role", "implementer", "--ref", "item-a", "--cause", "rework",
                "--complexity", "hard", "--risk", "high", "--current", "pool-a:engine-a@medium",
                "--available", "pool-a:engine-a", "--catalog", catalog)
        observation = ("--catalog", catalog, "--provider", "pool-a", "--model", "engine-a",
                       "--effort", "high", "--service-tier", "default")
        self.assertIn("dispatch-check: mismatch (approved_emergency)",
                      self.check("pool-a:engine-a@high", *observation, want=3))
        action = self.cli(*args, want=3).splitlines()[-1]
        self.assertIn("--approved --to pool-a:engine-a@high", action)
        self.assertIn("dispatch-check --selection", action)
        approved = (*args, "--approved", "--to", "pool-a:engine-a@high")
        self.assets.unlink()
        self.assertIn("activate the user-approved preferences.approved_emergency grant for engine-a@high",
                      self.cli(*approved, want=3))
        self.assertEqual([row["event"] for row in self.rows()], ["dispatch-check"])
        self.assets.write_text(grant)
        out = self.cli(*approved)
        selection = shlex.split(out.rsplit("dispatch-check ", 1)[-1])[1]
        self.assertIn("dispatch-check: ok",
                      self.cli("dispatch-check", "--ref", "item-a", "--selection", selection,
                               "--worker-run", "next-turn", *observation))
        self.assertIn("--approved --to pool-a:engine-a@high",
                      self.cli("escalate", "--role", "orchestrator", "--ref", "coordination",
                               "--cause", "findings", "--findings", "9", "--coordination", "2",
                               "--current", "pool-a:engine-a@medium", "--available", "pool-a:engine-a",
                               "--catalog", catalog, want=3))

    def test_orchestrator_emergency_fallback_respects_exact_ladder_rungs(self):
        catalog = self.root / "catalog.yaml"
        catalog.write_text(
            "models:\n"
            "  - {id: engine-a, name: Engine A, family: example, rating: rated, cost: normal, scores: {high: 62}}\n"
            "  - {id: engine-em, name: Engine Emergency, family: example, rating: rated, cost: emergency,"
            " scores: {medium: 60, high: 68}}\n")
        args = ("escalate", "--role", "orchestrator", "--ref", "coord-14", "--coordination", "2",
                "--current", "pool-a:engine-a@high", "--available", "pool-a:engine-a,pool-a:engine-em",
                "--catalog", catalog, "--ledger", self.ledger, "--repo-name", "demo")
        for ladder in ("['pool-a:engine-a@high']",
                       "['pool-a:engine-a@high', 'pool-a:engine-em@medium']",
                       "['pool-a:engine-a@high', 'pool-a:engine-em@high']"):
            self.assets.write_text(
                f"providers: [{{id: pool-a}}]\npreferences: {{orchestrator: {{ladder: {ladder}}}}}\n")
            for cause, flags, keep_code, keep_action in (
                ("status", (), 2, "no non-emergency escalation; keep pool-a/engine-a @ high"),
                ("findings", ("--findings", "9"), 0, "no same-provider rung above pool-a/engine-a @ high"),
            ):
                with self.subTest(ladder=ladder, cause=cause):
                    on_ladder = "engine-em@high" in ladder
                    out = self.cli(*args, "--cause", cause, *flags, want=3 if on_ladder else keep_code)
                    self.assertIn("--approved --to pool-a:engine-em@high" if on_ladder else keep_action, out)

        catalog.write_text(catalog.read_text().replace("cost: emergency,", "cost: emergency, coordinator: true,"))
        self.assets.write_text("providers: [{id: pool-a}]\npreferences: {approved_emergency: [engine-em]}\n")
        self.assertIn("coordinator mode excluded",
                      self.cli(*args, "--cause", "status", "--approved", "--to", "pool-a:engine-em@high", want=1))

    def test_t3_launch_reports_options_and_names_the_run_to_interrupt(self):
        raw = {"threadId": "thread-a", "projectId": "project-a", "runId": "run-a",
               "modelSelection": {"instanceId": "pool-a", "model": MODEL,
                                  "options": {"reasoningEffort": "extra-high", "serviceTier": "standard"}}}
        args = ("--harness", "t3", "dispatch-check", "--ref", "item-a", "--observed", "-")
        self.assertIn("dispatch-check: ok", self.cli(*args, "--expected", f"pool-a:{MODEL}@xhigh", data=raw))
        out = self.cli(*args, "--expected", EXPECTED, data=raw, want=3)
        self.assertIn('call t3_thread_interrupt {"threadId":"thread-a","stop":true,"runId":"run-a"}', out)

    def test_t3_default_only_provider_binds_an_omitted_tier(self):
        observation = self.receipt_fixture()
        observation["options"] = {"effort": "high"}
        self.select_receipt()
        self.assertIn("dispatch-check: ok", self.bind_receipt(data=observation))
        binding = next(row for row in self.rows() if row["event"] == "select")
        self.assertIs(binding["verified"], True)
        self.assertEqual(binding["effective_service_tier"], "default")

    def test_t3_accepts_normalized_observation_file(self):
        path = self.root / "observation.json"
        observation = {"provider": "codex", "model": MODEL, "effort": "low", "service_tier": "default"}
        path.write_text(json.dumps(observation))
        out = self.check(f"codex:{MODEL}@low", "--harness", "t3", "--observed", path,
                         "--worker-run", "delegate-1234abcd-1")
        self.assertIn("dispatch-check: ok", out)
        self.assertEqual(self.rows()[-1]["effective"], "codex:gpt-6-2-sol@low")
        self.assertEqual(self.rows()[-1]["run_id"], "delegate-1234abcd-1")

    def test_t3_missing_tier_advises_how_to_complete_normalized_evidence(self):
        observation = {"provider": "codex", "model": MODEL, "effort": "low"}
        args = (f"codex:{MODEL}@low", "--harness", "t3", "--observed", "-")
        out = self.check(*args, data=observation)
        self.assertIn("dispatch-check: unverified (service_tier)", out)
        prefix = "advisory: replace <observed service_tier> with the actual value and rerun with --observed - using this JSON: "
        template = json.loads(next(line.removeprefix(prefix) for line in out.splitlines() if line.startswith(prefix)))
        self.assertEqual(template, {**observation, "model": "gpt-6-2-sol", "service_tier": "<observed service_tier>"})
        self.assertIn("dispatch-check: ok", self.check(*args, data={**template, "service_tier": "default"}))

    def test_t3_provider_observations_verify_provider_model_and_effort(self):
        fixtures = ROOT / "tests/fixtures/dispatch"
        for name, expected in (("claude", "claudeAgent:claude-opus-5-5@high"),
                               ("codex", f"codex:{MODEL}@low"),
                               ("antigravity", "antigravity:gemini-4-neon@low")):
            with self.subTest(provider=name):
                path = fixtures / f"t3-{name}.json"
                out = self.check(expected, "--harness", "t3", "--observed", path)
                missing = ["service_tier"] if name == "codex" else []
                self.assertEqual(self.rows()[-1]["missing"], missing)
                self.assertIn("dispatch-check: unverified (service_tier)" if missing else "dispatch-check: ok", out)

    def test_t3_does_not_infer_default_for_a_fast_request(self):
        self.assets.write_text("preferences: {approved_fast: [pool-a]}\n"
                               "providers: [{id: pool-a, service_tier: fast-when-approved}]\n")
        (self.root / "catalog.local.yaml").write_text("quirks: {pool-a: {fast_quota_multiplier: 2}}\n")
        observation = {"providerInstanceId": "pool-a", "model": MODEL, "options": {"effort": "high"}}
        out = self.check(f"{EXPECTED},fast", "--harness", "t3", "--observed", "-", data=observation)
        self.assertIn("dispatch-check: unverified (service_tier)", out)

    def test_t3_configured_tier_option_must_be_observed(self):
        for provider in ("codex", " codex "):
            with self.subTest(provider=provider):
                observation = {"providerInstanceId": provider, "model": MODEL, "options": {"reasoningEffort": "high"}}
                out = self.check(f"codex:{MODEL}@high", "--harness", "t3", "--observed", "-", data=observation)
                self.assertIn("dispatch-check: unverified (service_tier)", out)

    def test_t3_default_only_provider_does_not_override_reported_tiers(self):
        observation = {"providerInstanceId": "pool-a", "model": MODEL, "options": {"effort": "high"}}
        args = (EXPECTED, "--harness", "t3", "--observed", "-")
        self.assertIn("dispatch-check: mismatch (service_tier",
                      self.check(*args, data={**observation, "effectiveServiceTier": "surprise"}, want=3))
        self.assertIn("dispatch-check: unverified (service_tier)",
                      self.check(*args, data={**observation, "options": {**observation["options"], "fastMode": "unknown"}}))

    def test_resumed_thread_reconfigures_in_place_with_active_selection(self):
        raw = {"threadId": "thread-a", "modelSelection": {"instanceId": "codex", "model": MODEL,
               "options": {"reasoningEffort": "medium", "serviceTier": "default"}}}
        args = ("--harness", "t3", "dispatch-check", "--resumed", "--ref", "item-a",
                "--expected", f"codex:{MODEL}@high", "--observed", "-")
        out = self.cli(*args, data=raw, want=3)
        action = out.splitlines()[-1]
        command, _, retry = action.removeprefix("action: call t3_thread_configure ").partition("; ")
        self.assertEqual(json.loads(command), {"threadId": "thread-a", "modelSelection": {
            "instanceId": "codex", "model": MODEL, "options": [
                {"id": "reasoningEffort", "value": "high"}, {"id": "serviceTier", "value": "default"}]}})
        self.assertIn("rerun dispatch-check", retry)
        self.assets.write_text(f"preferences: {{approved_emergency: [{{target: codex:*, until: {NOW}}}]}}\n")
        expired = (*args[:7], f"codex:{MODEL}@max", *args[8:])
        self.assertIn("action: rerun select before reconfiguring", self.cli(*expired, data=raw, want=3))

    def test_harness_alias_identifies_the_same_provider_pool(self):
        self.assets.write_text("providers:\n  - id: codex\n    aliases: {t3: [codex-work]}\n")
        raw = {"providerInstanceId": "codex-work", "model": MODEL,
               "options": {"reasoningEffort": "high", "serviceTier": "default"}}
        self.assertIn("dispatch-check: ok", self.cli("--harness", "t3", "dispatch-check", "--ref", "item-a",
                      "--expected", f"codex:{MODEL}@high", "--observed", "-", data=raw))

    def test_dated_snapshots_match_the_catalog_base_model(self):
        for base, snapshot in ((MODEL, MODEL + "-2026-11-01"), ("claude-opus-5-5", "claude-opus-5-5-20261101")):
            with self.subTest(snapshot=snapshot):
                self.assertIn("dispatch-check: ok", self.check(f"pool-a:{base}@high",
                              "--provider", "pool-a", "--model", base, "--executed-model", snapshot,
                              "--effort", "high", "--service-tier", "default"))

    def test_metered_policy_requires_an_exact_approved_selection(self):
        pool = "providers:\n  - id: pool-a\n    pay_per_use: true\n"
        flags = ("--provider", "pool-a", "--model", MODEL, "--effort", "high", "--service-tier", "default")
        self.assets.write_text(pool)
        self.check(EXPECTED, *flags, "--pay-per-use-approved", want=3)
        self.assertEqual(self.rows()[-1]["mismatches"], ["pay_per_use"])
        self.assets.write_text("preferences: {pay_per_use: ask}\n" + pool)
        self.check(EXPECTED, *flags, want=3)
        self.assertIn("dispatch-check: ok", self.check(EXPECTED, *flags, "--pay-per-use-approved"))
        self.check(f"pool-b:{MODEL}@high", *flags, "--pay-per-use-approved", want=3)
        self.assertIn("pay_per_use", self.rows()[-1]["mismatches"])

    def test_native_and_unsupported_harnesses_report_missing_fields(self):
        claude = {"type": "assistant", "message": {"model": "claude-opus-5-5"}}
        codex = json.loads((ROOT / "tests/fixtures/conformance/codex.json").read_text())["effective"]
        cases = (
            ("unmapped", EXPECTED, {"nothing": "reported"}, ["provider", "model", "effort", "service_tier"]),
            ("claude", "pool-a:claude-opus-5-5@high", claude, ["provider", "effort", "service_tier"]),
            ("codex", "pool-a:engine-a@high", codex, ["provider", "service_tier"]),
        )
        for harness, expected, data, missing in cases:
            with self.subTest(harness=harness):
                output = self.cli("--harness", harness, "dispatch-check", "--ref", "item-a",
                                  "--expected", expected, "--observed", "-", data=data)
                self.assertIn("dispatch-check: unverified", output)
                self.assertEqual(self.rows()[-1]["missing"], missing)

    def test_adapter_override_and_opt_out(self):
        self.assets.write_text("harnesses: {custom: {adapters: {dispatch: t3}}}\n")
        argv = ("--harness", "custom", "dispatch-check", "--ref", "item-a",
                "--expected", EXPECTED, "--observed", "-")
        raw = {"providerInstanceId": "pool-a", "model": MODEL,
               "options": {"reasoningEffort": "high", "serviceTier": "default"}}
        self.assertIn("dispatch-check: ok", self.cli(*argv, data=raw))
        self.assets.write_text("preferences: {dispatch: {verify: off}}\n")
        self.assertIn("dispatch-check: off", self.check(EXPECTED, "--observed", self.root / "missing.json"))
        self.assertEqual(len(self.rows()), 1)

    def test_item_records_worker_and_checks_in_one_command(self):
        plan = self.root / "work.md"
        plan.write_text("## Current state\n- Owner thread: owner-a\n\n"
                        "| ID | Item | State | Needs owner |\n|---|---|---|---|\n"
                        "| task | Work | pending | no |\n")
        dispatch = ("item", plan, "task", "--dispatch", "implementation")
        self.cli(*dispatch)
        record = (*dispatch, "--thread", "worker-a", "--worker-run", "run-a",
                  "--thread-harness", "t3", "--expected", EXPECTED, "--observed", "-")
        raw = {"childThreadId": "worker-a", "providerInstanceId": "pool-a", "model": MODEL, "runId": "run-a",
               "options": {"reasoningEffort": "low", "serviceTier": "default"}}
        self.cli(*record, data={**raw, "childThreadId": "worker-b"}, want=1)
        self.assertNotIn("worker-a", plan.read_text())
        for _ in range(2):
            self.assertIn("remove the stopped assignment", self.cli(*record, data=raw, want=3))
        self.assertIn("worker-a", plan.read_text())
        receipt = json.loads(plan.with_suffix(".md.dispatch.json").read_text())
        self.assertEqual(next(iter(receipt.values()))["run"], "run-a")
        self.assertEqual(len(self.rows()), 1)
        raw["options"]["reasoningEffort"] = "high"
        self.assertIn("dispatch-check: ok", self.cli(*record, data=raw))
        mismatch, verified = self.rows()
        self.assertEqual([mismatch["result"], verified["result"]], ["mismatch", "ok"])
        self.assertNotIn("run_id", mismatch)
        self.assertEqual((verified["run_id"], verified["effective"]), ("run-a", "pool-a:gpt-6-2-sol@high"))
        self.assets.write_text("preferences: {dispatch: {verify: off}}\n")
        self.assertTrue(self.cli(*record, data=raw).endswith("action: none; dispatch already recorded\n"))

    def test_encoded_child_and_explicit_run_replay_only_exact_binding(self):
        raw = self.receipt_fixture()
        raw.pop("runId")
        run = "run:thread:thread%3Adelegated-task%3Acommand%253Amcp%253Aabc:ordinal:1"
        self.select_receipt()
        self.cli("dispatch-check", "--selection", "selection-api", "--ref", "api", "--harness", "t3",
                 "--catalog", self.catalog, "--worker-run", run, "--observed", "-", data=raw)
        self.bind_receipt(data={**raw, "childRunId": run})
        self.bind_receipt(data={**raw, "childRunId": run.replace("%253A", "%3A")}, want=1)
        self.assertEqual([r["worker_run"] for r in self.rows() if r["event"] == "select"], [run])

    def test_encoded_interrupt_and_unusable_optional_observations(self):
        run = "run:thread:mcp%3Alaunch%3Aabc:ordinal:1"
        raw = {"threadId": "thread-a", "projectId": "project-a", "runId": run,
               "modelSelection": {"instanceId": "pool-a", "model": MODEL,
                                  "options": {"reasoningEffort": "extra-high", "serviceTier": "standard"}}}
        args = ("--harness", "t3", "--observed", "-")
        self.assertIn(f'"runId":"{run}"', self.check(EXPECTED, *args, data=raw, want=3))

    def test_unusable_optional_observation_is_ignored(self):
        args = ("--harness", "t3", "--observed", "-")
        raw = {"instanceId": "pool-a", "model": MODEL, "options": {"effort": "extra-high", "serviceTier": "standard"}}
        for bad in ("bad id", 123, "x" * 250):
            self.assertIn("dispatch-check: ok", self.check(f"pool-a:{MODEL}@xhigh", *args, data={**raw, "runId": bad}))

    def test_invalid_optional_run_does_not_drop_friction(self):
        result = run_cli(ORCH, "log", "--event", "friction", "--category", "navigation", "--ref", "task-0", "--note", "x",
                 "--severity", "P3", "--unlinked", "--run-id", "bad id", "--assets", str(self.assets),
                         cwd=self.root, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertNotIn("run_id", self.rows()[0])

    def test_invalid_binding_is_actionable_and_bounded(self):
        raw = self.receipt_fixture()
        self.select_receipt()
        for bad in ("bad%20id", "bad%", "x" * 201, {"x": "y" * 3000}):
            out = self.bind_receipt(data={**raw, "runId": bad}, want=1)
            self.assertIn("--worker-run", out)
            self.assertIn("invalid run ID", out)
            self.assertLess(len(out), 600)

    def test_encoded_legacy_worker_passes_receipt_audit(self):
        raw = self.receipt_fixture()
        self.select_receipt()
        self.bind_receipt(data=raw)
        self.ledger.write_text(self.ledger.read_text().replace("run-api", "run%3Aapi"))
        self.assertNotIn("invalid selection binding", self.cli("ledger-check"))

    def test_decoded_hint_uses_the_unique_observed_child_turn(self):
        observation = self.receipt_fixture()
        observation.pop("runId")
        encoded = "run:thread:thread%3Adelegated-task%3Acommand%253Amcp:ordinal:1"
        decoded = "run:thread:thread:delegated-task:command:mcp:ordinal:1"
        observation["childRunId"] = encoded
        self.select_receipt()
        args = ("dispatch-check", "--ref", "api", "--harness", "t3", "--catalog", self.catalog,
                "--worker-run", decoded, "--observed", "-")
        for flags in (("--expected", "pool-b:engine-b@high"), ("--selection", "selection-api"), ("--selection", "selection-api")):
            self.assertIn(f"recorded turn: {encoded}; pass this exact spelling", self.cli(*args, *flags, data=observation))
        self.assertNotIn("recorded turn", self.cli(*args[:-4], "--worker-run", encoded, "--observed", "-",
                                                   "--selection", "selection-api", data=observation))
        self.assertEqual([r["worker_run"] for r in self.rows() if r["event"] == "select"], [encoded])
        self.assertTrue(all(r["run_id"] == encoded for r in self.rows() if r["event"] == "dispatch-check"))
        other = encoded.replace("%253A", "%3A")
        out = self.cli(*args, "--expected", "pool-b:engine-b@high", data={**observation, "childRunId": other}, want=1)
        self.assertIn("--worker-run=" + other, out)

    def test_bound_receipt_names_its_turn_for_another_explicit_run(self):
        observation = self.receipt_fixture()
        observation.pop("runId")
        self.select_receipt()
        args = ("dispatch-check", "--selection", "selection-api", "--ref", "api", "--harness", "t3",
                "--catalog", self.catalog, "--observed", "-")
        self.cli(*args, "--worker-run", "turn-one", data=observation)
        before = self.ledger.read_text()
        out = self.cli(*args, "--worker-run", "turn-two", data=observation, want=1)
        self.assertIn("action: use an observation for the recorded worker and run with --worker-run=turn-one", out)
        self.assertEqual(self.ledger.read_text(), before)

    def test_legacy_decoded_binding_replays_with_the_observed_child_turn(self):
        observation = self.receipt_fixture()
        observation.pop("runId")
        encoded = "run:thread:thread%3Adelegated-task%3Acommand%253Amcp:ordinal:1"
        decoded = "run:thread:thread:delegated-task:command:mcp:ordinal:1"
        self.select_receipt()
        args = ("dispatch-check", "--selection", "selection-api", "--ref", "api", "--harness", "t3",
                "--catalog", self.catalog, "--observed", "-")
        self.cli(*args, "--worker-run", decoded, data=observation)
        exact = self.ledger.read_text()
        legacy = "".join(json.dumps({k: v for k, v in json.loads(line).items() if k != "exact_run"}) + "\n"
                         for line in exact.splitlines())
        child = {**observation, "childRunId": encoded}
        for flags in ((), ("--worker-run", decoded), ("--worker-run", encoded)):
            with self.subTest(flags=flags):
                self.ledger.write_text(legacy)
                out = self.cli(*args, *flags, data=child)
                self.assertIn(f"recorded turn: {decoded}; pass this exact spelling", out)
                self.assertIn("action: none; dispatch verified", out)
                select = [r for r in self.rows() if r["event"] == "select"]
                self.assertEqual([(r["worker_run"], "exact_run" in r) for r in select], [(decoded, False)])
        other = encoded.replace("%253A", "%3A")
        known = json.dumps({"event": "dispatch-check", "ref": "api", "run_id": other, "exact_run": True}) + "\n"
        for ledger in (exact, legacy + known):
            with self.subTest(exact=ledger == exact):
                self.ledger.write_text(ledger)
                self.assertIn("use an observation for the recorded worker and run", self.cli(*args, data=child, want=1))
                self.assertEqual(self.ledger.read_text(), ledger)

    def test_empty_observed_turn_does_not_bind_a_fallback(self):
        observation = self.receipt_fixture()
        self.select_receipt()
        out = self.cli("dispatch-check", "--ref", "api", "--harness", "t3", "--catalog", self.catalog,
                       "--selection", "selection-api", "--worker-run", "hint", "--observed", "-",
                       data={**observation, "runId": ""}, want=1)
        self.assertIn("invalid run ID", out)
