"""Replay sanitized harness evidence through the public offline commands."""

import json
from pathlib import Path
import tempfile
import unittest

from tests._isolation import isolate_module as setUpModule, run_cli
from tests.harness_fixture_evidence import harness_fixture_evidence

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills/agent-orchestration/scripts"
ORCH = SCRIPTS / "orch.py"
FIXTURES = ROOT / "tests/fixtures/conformance"
CATALOG = ROOT / "tests/fixtures/behaviour/inputs/catalog.yaml"
NOW = "2026-11-20T20:02:00Z"


class HarnessConformance(unittest.TestCase):
    def replay(self, harness, root):
        fixture = json.loads((FIXTURES / f"{harness}.json").read_text(encoding="utf-8"))
        self.assertEqual((fixture["schema"], fixture["harness"]), (1, harness))
        evidence = harness_fixture_evidence(fixture)
        self.assertTrue(evidence["stopped"])
        self.assertFalse(harness_fixture_evidence({**fixture, "stop": {}})["stopped"])
        self.assertFalse(harness_fixture_evidence({**fixture, "cancel": {}})["stopped"])
        if harness == "t3":
            self.assertEqual(evidence["capability"], {
                "pool-a": "supported", "pool-b": "supported", "pool-c": "unsupported", "pool-d": "unknown",
            })
            self.assertFalse(harness_fixture_evidence({
                **fixture, "stop": {**fixture["stop"], "hasPendingChildRuns": True},
            })["stopped"])
            self.assertEqual(evidence["effective"], "pool-a:engine-b@high")
            discovery = root / "discovery.json"
            discovery.write_text(json.dumps(fixture["discovery"]), encoding="utf-8")
            available = "@" + str(discovery)
        else:
            self.assertEqual(evidence["capability"], {"high": "supported"})
            self.assertEqual(harness_fixture_evidence({
                **fixture, "requested": "pool-a:engine-a@low",
            })["capability"], {"low": "unsupported"})
            self.assertEqual(harness_fixture_evidence({
                **fixture, "discovery": {},
            })["capability"], {"high": "unknown"})
            self.assertFalse(harness_fixture_evidence({
                **fixture, "stop": {**fixture["stop"], "payload": {**fixture["stop"]["payload"], "turn_id": "another-turn"}},
            })["stopped"])
            self.assertEqual(evidence["effective"], fixture["requested"])
            available = ",".join(evidence["available"])
        self.assertIsNone(harness_fixture_evidence({**fixture, "effective": {}})["effective"])
        assets = root / "assets.yaml"
        assets.write_text(
            "providers:\n  - id: pool-a\n    status: ok\n  - id: pool-b\n    status: exhausted\n"
            "    reset_at: 2026-11-21T00:00:00Z\n", encoding="utf-8",
        )

        def cli(*args):
            result = run_cli(ORCH, "--harness", harness, *map(str, args), "--assets", str(assets),
                             "--now", NOW, cwd=root, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return result.stdout

        selection = cli("select", "--complexity", "standard", "--risk", "low",
                        "--catalog", CATALOG, "--available", available)
        self.assertIn("dispatch pool-a/engine-a @ high", selection)
        self.assertNotIn("pool-c", selection)
        self.assertNotIn("pool-d", selection)
        log = cli("log", "--event", "select", "--repo", "example", "--ledger", root / "ledger.jsonl",
                  "--complexity", "standard", "--risk", "low", "--provider", "pool-a", "--model", "engine-a",
                  "--effort", "high", "--requested", fixture["requested"], "--effective", evidence["effective"])
        self.assertEqual("differs from requested" in log, harness == "t3")

        plans = root / "plans"
        plans.mkdir()
        plan = plans / "example.md"
        plan.write_text("## Current state\n- Owner thread: example-owner\n", encoding="utf-8")
        cli("item", plan, "Task", "--new", "--state", "running", "--thread", evidence["thread"])
        paths = []
        for i, page in enumerate(fixture["pages"]):
            path = root / f"page-{i}.json"
            if harness == "codex":
                path = path.with_suffix(".jsonl")
                records = [*page, fixture["effective"], fixture["stop"]] if i == 0 else page
                payload = "".join(json.dumps(record) + "\n" for record in records)
            else:
                payload = json.dumps(page)
            path.write_text(payload, encoding="utf-8")
            paths.append(path)
        expected = "cancelled" if harness == "t3" else "interrupted"
        snapshot = root / "snapshot.json"
        cli("snapshot", "--from", harness, *paths, "--out", snapshot)
        rows = json.loads(snapshot.read_text(encoding="utf-8"))["threads"]
        self.assertEqual(len(rows), 2)
        row = next(row for row in rows if row["id"] == evidence["thread"])
        self.assertEqual((row["status"], row["last_run_outcome"]), ("idle", expected))
        tick = cli("tick", "--from", harness, *paths, "--mine", "example-owner")
        self.assertIn(f"conversations: 1 {expected}", tick)
        self.assertIn("Worker ID: " + evidence["thread"], tick)

    def test_codex(self):
        self.run_fixture("codex")

    def test_t3(self):
        self.run_fixture("t3")

    def run_fixture(self, harness):
        import sys
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp, patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
            self.replay(harness, Path(tmp))
