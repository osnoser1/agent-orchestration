"""Exercise canonical pool state through the public commands."""

import json
from pathlib import Path
import tempfile
import unittest

from tests._isolation import isolate_module as setUpModule, run_cli

ROOT = Path(__file__).resolve().parents[1]
ORCH = ROOT / "skills" / "agent-orchestration" / "scripts" / "orch.py"
NOW = "2026-11-20T21:00:00Z"
CATALOG = ROOT / "tests" / "fixtures" / "behaviour" / "inputs" / "catalog.yaml"


class HarnessCli(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.assets = self.directory / "assets.yaml"
        self.assets.write_text(
            "preferences: {approved_fast: [pool-shared]}\n"
            "providers:\n"
            "  - id: pool-shared\n"
            "    aliases: {direct: [route-direct], gateway: [route-gateway]}\n"
            "    probe: {kind: codex}\n"
            "  - id: pool-hidden\n"
            "    aliases: {direct: [route-hidden]}\n"
            "harnesses:\n"
            "  direct:\n"
            "    providers: {pool-shared: {service_tier: fast-when-approved}}\n"
            "    preferences: {owner_language: es}\n"
            "    adapters: {snapshot: t3}\n"
            "  gateway:\n"
            "    providers: {pool-shared: {service_tier: default}}\n",
            encoding="utf-8",
        )
        self.catalog = self.directory / "catalog.yaml"
        self.catalog.write_text(
            CATALOG.read_text(encoding="utf-8").replace("version: 1\n", "version: 1\nquirks: {codex: {fast_quota_multiplier: 2}}\n"),
            encoding="utf-8",
        )

    def run_orch(self, harness, *argv, want=0):
        result = run_cli(ORCH, "--harness", harness, *argv, "--assets", str(self.assets), "--now", NOW,
                         cwd=self.directory, capture_output=True, text=True)
        self.assertEqual(result.returncode, want, result.stdout + result.stderr)
        return result.stdout + result.stderr

    def select(self, harness, discovery, want=0):
        return self.run_orch(harness, "select", "--complexity", "standard", "--risk", "low",
                             "--catalog", str(self.catalog), "--available", discovery, want=want)

    def test_selection_filters_before_ranking_and_alias_state_survives_switch(self):
        direct = "route-direct:engine-a,route-hidden:engine-b"
        selected = self.select("direct", direct)
        self.assertIn("dispatch route-direct/engine-a", selected)
        self.assertIn("service_tier=fast", selected)
        self.assertNotIn("route-hidden", selected)
        self.assertNotIn("engine-b", selected)
        self.run_orch("direct", "exhaust", "route-direct", "Try again in 2 hours")
        self.assertIn("exhausted", self.select("gateway", "route-gateway:engine-a", want=4))
        self.run_orch("gateway", "status", "route-gateway", "ok")
        self.assertIn("dispatch route-direct/engine-a", self.select("direct", direct))
        data = self.assets.read_text(encoding="utf-8")
        self.assertIn("- id: pool-shared", data)
        self.assertNotIn("- id: route-direct", data)
        self.assertNotIn("- id: route-gateway", data)
        self.assertIn("service_tier=default", self.select("gateway", "route-gateway:engine-a"))

    def test_invalid_alias_cannot_dispatch_against_an_exhausted_pool(self):
        assets = "providers:\n  - id: pool-shared\n    aliases: route-direct\n    status: exhausted\n"
        self.assets.write_text(assets, encoding="utf-8")
        out = self.select("direct", "route-direct:engine-a", want=1)
        self.assertIn("action: run orch.py check and fix provider aliases", out)
        self.assertNotIn("dispatch", out)
        out = self.run_orch("direct", "check", "--available", "route-direct:engine-a", want=1)
        self.assertIn("expected a list of provider IDs", out)
        self.assertEqual(self.assets.read_text(encoding="utf-8"), assets)

    def test_flow_pool_alias_write_fails_without_creating_a_second_pool(self):
        for providers in (
            "providers:\n  - {id: pool-shared, aliases: {direct: [route-direct]}}\n",
            "providers: [{id: pool-shared, aliases: {direct: [route-direct]}}]\n",
        ):
            with self.subTest(providers=providers):
                self.assets.write_text(providers, encoding="utf-8")
                out = self.run_orch("direct", "exhaust", "route-direct", "Try again in 2 hours", want=1)
                self.assertIn("action: write providers as a block list", out)
                self.assertEqual(self.assets.read_text(encoding="utf-8"), providers)

    def test_snapshot_and_report_take_harness_defaults(self):
        listing = self.directory / "threads.json"
        listing.write_text('{"threads": [{"threadId":"worker", "status":"idle"}]}', encoding="utf-8")
        snapshot = self.directory / "snapshot.json"
        self.run_orch("direct", "snapshot", str(listing), "--out", str(snapshot))
        self.assertEqual(json.loads(snapshot.read_text())["threads"][0]["id"], "worker")
        out = self.run_orch("direct", "report", "--event", "example", "--kind", "update",
                            "--repo", str(ROOT), "--available", "route-direct:engine-a")
        self.assertIn("report once in es", out)
        self.assertIn("with the same --available", out)

    def test_board_masks_recognized_unavailable_labels_in_item_cells(self):
        self.directory.joinpath("catalog.local.yaml").write_text(CATALOG.read_text(encoding="utf-8"), encoding="utf-8")
        plans = self.directory / "plans"
        plans.mkdir()
        plans.joinpath("example.md").write_text(
            "# Example\n\n## Current state\n\n"
            "| ID | Item | State | Needs owner | Note |\n"
            "|---|---|---|---|---|\n"
            "| one | Compare Engine A and Engine B | pending | no | family-b engine-b |\n",
            encoding="utf-8",
        )
        out = self.run_orch("direct", "board", "--json", "--plans-dir", str(plans),
                            "--available", "route-direct:engine-a,route-hidden:engine-b")
        self.assertIn("Engine A", out)
        self.assertNotIn("Engine B", out)
        self.assertNotIn("family-b", out)
        self.assertNotIn("engine-b", out)
