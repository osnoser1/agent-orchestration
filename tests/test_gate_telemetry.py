import argparse
import json
from pathlib import Path
import shlex
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tests._isolation import isolate_module, run_cli
from tests._orch_test_support import orch

setUpModule = isolate_module


ORCH = Path(__file__).resolve().parents[1] / "skills/agent-orchestration/scripts/orch.py"
START = "2026-11-20T21:00:00Z"
END = "2026-11-20T21:10:00Z"


class GateTelemetryFixture:
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.assets = self.root / "assets.yaml"
        self.ledger = self.root / "ledger.jsonl"
        self.index = self.ledger.with_suffix(".jsonl.gates.json")
        (self.root / "AGENTS.md").write_text(
            "## Orchestration\n- Repo-name: example\n- Prod: prod.example\n")
        def git(*args):
            subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True)
        git("init", "-q")
        git("add", "AGENTS.md")
        git("remote", "add", "origin", "https://example.invalid/repo.git")
        git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-qm", "base")
        git("update-ref", "refs/remotes/origin/main", "HEAD")
        git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")

    def cli(self, *args, now=START, rc=0):
        result = run_cli(ORCH, *args, "--assets", self.assets, "--now", now, cwd=self.root,
                         capture_output=True, text=True)
        self.assertEqual(result.returncode, rc, result.stdout + result.stderr)
        self.assertRegex(result.stdout.splitlines()[-1], r"^(action|ok|error): ")
        return result.stdout

    def gate_reasons(self, gate):
        rows = (json.loads(line) for line in self.ledger.read_text().splitlines())
        return [row["reason"] for row in rows if row.get("event") == "gate" and row["gate"] == gate]


class GateTelemetryTests(GateTelemetryFixture, unittest.TestCase):
    def start_candidate(self):
        subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                        "commit", "--allow-empty", "-qm", "head"], cwd=self.root, check=True)

    def test_manual_and_auto_resolutions_and_retro_threshold(self):
        self.start_candidate()
        land = ("land-check", "--ref", "PR-42", "--risk", "high",
                "--available", "codex:gpt-6.2-sol")
        self.assets.write_text("preferences: {ledger: {usage_enabled: false}}\n"
                               "followups:\n  - {ref: current-task, kind: preferred-review, needs: T1}\n")
        self.cli(*land, rc=3)
        self.cli("followups", "--done", "current-task", now=END)
        self.cli(*land, now=END)

        prod = ("prod-check", "--target", "prod.example")
        self.cli(*prod, rc=3)
        subprocess.run(["git", "update-ref", "refs/remotes/origin/main", "HEAD"], cwd=self.root, check=True)
        self.cli(*prod, "--landed", now=END)

        report = self.cli("history", "--gates")
        self.assertIn("land-check: holds 1, auto-resolved 0, manually cleared 1, open 0, median wait 600s", report)
        self.assertIn("prod-check: holds 1, auto-resolved 1, manually cleared 0, open 0, median wait 600s", report)
        self.assertNotIn("land-check:", self.cli("history", "--gates", "--since", END))
        self.assertIn("land-check:", self.cli("history", "--gates", "--repo", "example", "--ref", "PR-42"))
        self.assertNotIn("land-check:", self.cli("history", "--gates", "--repo", "other"))
        self.assertIn("ISO timestamp", self.cli("history", "--gates", "--since", "2026-11-20", rc=1))
        self.assertNotIn("gate friction:", self.cli("retro-check", "--repo", "example", now=END))
        self.assets.write_text("preferences: {retro: {gate_min_resolved: 1}}\n")
        self.assertIn("gate friction: land-check manual clears 1/1 (100% > 30%)",
                      self.cli("retro-check", "--repo", "example", now=END))
        self.assertNotIn("gate friction:", self.cli("retro-check", "--repo", "agent-orchestration", now=END))
        self.assets.write_text("preferences: {retro: {gate_min_resolved: 1, upstream_auto: [maintainers/agent-orchestration]}}\n")
        self.assertNotIn("gate friction:", self.cli("retro-check", "--repo", "example", now=END))
        retro = self.cli("retro-check", "--repo", "agent-orchestration", now=END)
        self.assertIn("gate friction: land-check manual clears 1/1 (100% > 30%)", retro)
        self.assets.write_text("preferences: {retro: {gate_min_resolved: 1, gate_manual_clear_ratio: 1, upstream_auto: [maintainers/agent-orchestration]}}\n")
        self.assertNotIn("gate friction:", self.cli("retro-check", "--repo", "agent-orchestration", now=END))

    def test_only_gate_codes_and_safe_item_refs_go_in_the_ledger(self):
        ref = "prompt: PRIVATE SOURCE sk-proj-secret_value_goes_here"
        self.cli("land-check", "--ref", ref, "--risk", "low", "--entry", "orphan", rc=3)
        rows = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        row, signal = rows
        self.assertEqual(signal["signature"], "hold:land-check:followup-arguments")
        self.assertEqual(set(row), {"event", "gate", "ref", "reason", "ts", "component", "skill_version",
                                    "host_id", "idempotency_key"})
        self.assertTrue(all(entry["skill_version"] == orch._ledger.installed_skill_version() for entry in rows))
        self.assertEqual(row["component"], "skill:agent-orchestration")
        self.assertEqual((row["event"], row["gate"], row["reason"]), ("gate", "land-check", "followup-arguments"))
        self.assertNotIn("PRIVATE", json.dumps(rows))
        self.assertNotIn("secret", json.dumps(rows))

    def test_unchanged_inputs_are_a_separate_manual_signal(self):
        args = argparse.Namespace(assets=str(self.assets))
        inputs = {"head": "unchanged", "evidence": ["PRIVATE INPUT"]}
        gate = orch._Gate(args, "land-check", "PR-17", repo="example", now=orch.get_now(START))
        gate.inputs = inputs
        gate.hold("review-required")
        retry = orch._Gate(args, "land-check", "PR-17", repo="example", now=orch.get_now(END))
        retry.inputs = dict(inputs)
        retry.passed()
        self.assertIn("manually cleared 1 (1 unchanged-input), open 0, median wait 600s",
                      self.cli("history", "--gates"))
        self.assertNotIn("PRIVATE INPUT", self.ledger.read_text())
        self.assertFalse(self.index.exists())

    def test_followups_match_all_blockers_and_use_the_selected_ledger(self):
        self.start_candidate()
        alternate = self.root / "project-ledger.jsonl"
        self.assets.write_text("followups:\n"
                               "  - {ref: PR-42, kind: preferred-review, needs: T1}\n"
                               "  - {ref: current-task, kind: preferred-review, needs: T1}\n"
                               "  - {ref: PR-99, kind: preferred-review, needs: T1}\n")
        hold = self.cli("land-check", "--ref", "PR-42", "--risk", "high",
                        "--available", "codex:gpt-6.2-sol", "--ledger", alternate, rc=3)
        self.assertIn("--ledger", hold.splitlines()[-1])
        for ref in ("PR-99", "PR-42"):
            self.cli("followups", "--done", ref, "--ledger", alternate, now=END)
            self.assertIn("manually cleared 0, open 1", self.cli("history", "--gates", "--ledger", alternate))
        self.cli("followups", "--done", "current-task", "--ledger", alternate, now=END)
        self.assertIn("manually cleared 1, open 0", self.cli("history", "--gates", "--ledger", alternate))
        self.assertFalse(self.ledger.exists())

    def test_clear_followup_entry_is_a_manual_landing_resolution(self):
        self.start_candidate()
        alternate = self.root / "project-ledger.jsonl"
        self.assets.write_text("followups:\n"
                               "  - {ref: current-task, kind: preferred-review, needs: T1}\n")
        land = ("land-check", "--ref", "PR-42", "--risk", "high", "--ledger", alternate)
        held = self.cli(*land, rc=3)
        recovery = next(line.split(": ", 1)[1] for line in held.splitlines()
                        if line.startswith("if stale, clear and retry: "))
        args = shlex.split(recovery)
        self.assertIn(str(alternate), args)
        entry = args[args.index("--entry") + 1]
        self.cli(*land, "--clear-followup", "current-task", "--entry", entry, now=END)
        report = self.cli("history", "--gates", "--ledger", alternate)
        self.assertIn("land-check: holds 1, auto-resolved 0, manually cleared 1, open 0, median wait 600s", report)
        self.assertIn('"reason":"resolved-followups-done"', alternate.read_text())
        self.assertFalse(self.ledger.exists())

    def test_explicit_override_resolves_the_matching_production_hold(self):
        args = ("prod-check", "--target", "prod.example")
        self.cli(*args, rc=3)
        self.cli(*args, "--plan-exception", now=END)
        self.assertIn("manually cleared 1, open 0", self.cli("history", "--gates"))
        self.assertIn('"reason":"resolved-exception"', self.ledger.read_text())

    def test_repo_override_changes_the_retro_ratio(self):
        args = ("prod-check", "--target", "prod.example")
        self.cli(*args, rc=3)
        self.cli(*args, "--plan-exception", now=END)
        policy = self.root / "AGENTS.md"
        original = policy.read_text()
        policy.write_text(original + '- Retro: {"gate_min_resolved": 1}\n')
        self.assertIn("gate friction: prod-check manual clears 1/1 (100% > 30%)",
                      self.cli("retro-check", "--repo", "example", now=END))
        policy.write_text(original + '- Retro: {"gate_min_resolved": 1, "gate_manual_clear_ratio": 1}\n')
        self.assertNotIn("gate friction:", self.cli("retro-check", "--repo", "example", now=END))

    def test_retries_keep_the_first_episode_timestamp(self):
        cmd = ("prod-check", "--target", "prod.example")
        self.cli(*cmd, rc=3)
        self.cli(*cmd, rc=3, now="2026-11-20T21:01:00Z")
        first = self.ledger.read_text().splitlines()
        self.assertEqual(len(first), 1)
        # A duplicate from an older writer or a distinct reason still describes the same episode.
        retry = {**json.loads(first[0]), "ts": "2026-11-20T21:03:00Z"}
        with self.ledger.open("a") as stream:
            stream.write(json.dumps(retry) + "\n")
        self.cli(*cmd, "--landed", now=END)
        self.assertIn("holds 1, auto-resolved 1, manually cleared 0, open 0, median wait 600s",
                      self.cli("history", "--gates"))
        self.assertNotIn("prod-check:", self.cli("history", "--gates", "--since", retry["ts"]))
        self.assertFalse(self.index.exists())

    def test_damaged_index_recovers_on_pass_and_future_hold(self):
        cmd = ("prod-check", "--target", "prod.example")
        for malformed in ('{"prod-check:example/prod.example":5}', '{invalid json'):
            with self.subTest(malformed=malformed):
                self.index.write_text(malformed)
                out = self.cli(*cmd, "--landed", now=END)
                self.assertIn("invalid gate index", out)
                self.assertIn("action: delegate with production scope", out)
                self.assertFalse(self.index.exists())
                self.cli(*cmd, rc=3)
                self.assertTrue(self.index.exists())

    def test_empty_index_skips_repository_discovery(self):
        self.index.write_text("{}")
        args = argparse.Namespace(assets=str(self.assets))
        with patch.object(orch, "_log_repo") as discover:
            orch._Gate(args, "prod-check", "prod.example").passed()
        discover.assert_not_called()
        self.assertFalse(self.index.exists())

    def test_clearing_one_of_two_identical_followups_leaves_the_hold_open(self):
        args = argparse.Namespace(assets=str(self.assets))
        entry = {"kind": "preferred-review", "ref": "PR-42", "needs": "T1"}
        gate = orch._Gate(args, "land-check", "PR-42", repo="example", now=orch.get_now(START))
        gate.hold("review-followup-ready", followups=[entry, dict(entry)])
        pending = json.loads(self.index.read_text())
        self.index.write_text(json.dumps({**pending, "invalid-gate-entry": 5}))
        orch._gate_followups_cleared(args, [entry], orch.get_now(END))
        self.assertIn("manually cleared 0, open 1", self.cli("history", "--gates"))
        orch._gate_followups_cleared(args, [entry], orch.get_now(END), reason="resolved-association")
        self.assertIn("manually cleared 1, open 0", self.cli("history", "--gates"))
        self.assertIn('"reason":"resolved-association"', self.ledger.read_text())

    def test_followup_done_equals_preserves_ledger(self):
        args = argparse.Namespace(ledger="project.jsonl")
        self.assertEqual(orch._orch_command(args, "followups", "--done=PR-42"),
                         "orch.py followups --done=PR-42 --ledger project.jsonl")

    def test_only_structured_issue_and_pr_labels_are_retained(self):
        args = argparse.Namespace(assets=str(self.assets))
        for ref in ("password-Tr0ub4dor3-xyz", "eyJabc.eyJdef.signature", "PR-42", "team/example#12", "#3"):
            orch._Gate(args, "land-check", ref, repo="example").hold("review-required")
        entries = map(json.loads, self.ledger.read_text().splitlines())
        rows = [row["ref"] for row in entries if row["event"] == "gate"]
        self.assertTrue(all(ref.startswith("example/item-") for ref in rows[:2]))
        self.assertEqual(rows[2:], ["example/PR-42", "example/team/example#12", "example/#3"])

    def test_retro_ratio_uses_classified_resolutions_and_a_minimum_sample(self):
        args = argparse.Namespace(assets=str(self.assets))
        for ref in ("PR-1", "PR-2", "PR-3", "PR-4"):
            gate = orch._Gate(args, "land-check", ref, repo="example", now=orch.get_now(START))
            gate.hold("review-required")
            if ref != "PR-4":
                gate.passed(manual="exception")
        out = self.cli("retro-check", "--repo", "example", now=END)
        self.assertIn("gate friction: land-check manual clears 3/3 (100% > 30%)", out)
        self.assets.write_text("preferences: {retro: {gate_min_resolved: 4}}\n")
        self.assertNotIn("gate friction:", self.cli("retro-check", "--repo", "example", now=END))

    def test_gate_repo_falls_back_to_checkout_basename(self):
        checkout = self.root / "checkout-1234abcd"
        checkout.mkdir()
        args = argparse.Namespace(assets=str(self.assets))
        with patch.object(orch, "_log_repo", return_value=None):
            orch._Gate(args, "land-check", "PR-42", root=checkout).hold("review-ledger")
        gate, signal = map(json.loads, self.ledger.read_text().splitlines())
        self.assertEqual(gate["ref"], "checkout-1234abcd/PR-42")
        self.assertEqual(signal["repo"], "checkout-1234abcd")
