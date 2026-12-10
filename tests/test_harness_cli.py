"""Exercise canonical pool state through the public commands."""

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from tests._isolation import isolate_module, run_cli

setUpModule = isolate_module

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
        harness_arg = ("--harness", harness) if harness else ()
        env = {key: os.environ[key] for key in ("HOME", "PATH")}
        result = run_cli(ORCH, *harness_arg, *argv, "--assets", str(self.assets), "--now", NOW,
                         cwd=self.directory, env=env, capture_output=True, text=True)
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

    def test_quota_writes_without_a_harness_resolve_global_and_unique_scoped_aliases(self):
        fixture = self.assets.read_text().replace(
            "    aliases: {direct: [route-hidden]}", "    aliases: [route-hidden]",
        )
        self.assets.write_text(fixture)
        decision = self.run_orch(None, "exhaust", "route-direct", "Try again in 2 hours",
                                 "--complexity", "standard", "--risk", "low",
                                 "--available", "route-direct:engine-a", "--catalog", str(self.catalog), want=4)
        self.assertNotIn("dispatch route-direct", decision)
        self.assertIn("exhausted", self.select("gateway", "route-gateway:engine-a", want=4))
        self.run_orch(None, "status", "route-gateway", "ok")
        self.run_orch(None, "status", "route-hidden", "low")
        self.assertIn("dispatch route-direct/engine-a", self.select("direct", "route-direct:engine-a"))
        current = self.assets.read_text()
        self.assertIn("status: low", current)
        self.assertEqual(current.count("  - id:"), 2)

    def test_quota_writes_without_a_harness_reject_ambiguous_scoped_aliases(self):
        self.assets.write_text(
            "providers:\n"
            "  - id: pool-a\n"
            "    aliases: {direct: route}\n"
            "  - id: pool-b\n"
            "    aliases: {gateway: route}\n",
        )
        original = self.assets.read_bytes()
        result = self.run_orch(None, "status", "route", "ok", want=1)
        self.assertIn("--harness", result)
        self.assertEqual(self.assets.read_bytes(), original)

    def test_duplicate_providers_without_aliases_name_the_duplicate(self):
        self.assets.write_text("providers: [{id: pool-a}, {id: pool-a}]\n")
        for command in ("select", "check"):
            args = ("--complexity", "standard", "--risk", "low") if command == "select" else ()
            result = self.run_orch("direct", command, *args, "--available", "pool-a:engine-a", want=1)
            self.assertIn("duplicate canonical provider ID 'pool-a'", result)
            self.assertNotIn("fix provider aliases", result)

    def test_case_duplicate_legacy_providers_fail_closed_in_both_views(self):
        original = ("providers:\n  - id: pool-a\n  - id: Pool-A\n"
                    "    status: exhausted\n    exhausted_until: 2026-11-22T00:00:00Z\n")
        commands = (
            ("select", "--complexity", "standard", "--risk", "low"),
            ("escalate", "--role", "implementer", "--ref", "x", "--cause", "rework",
             "--current", "pool-a:engine-a@medium", "--dry-run"),
            ("exhaust", "Pool-A", "Try again in 2 hours", "--complexity", "standard", "--risk", "low"),
        )
        for harness in (None, "t3"):
            for command in commands:
                with self.subTest(harness=harness, command=command[0]):
                    self.assets.write_text(original)
                    output = self.run_orch(harness, *command, "--available", "Pool-A:engine-a",
                                           "--catalog", str(self.catalog), want=1)
                    self.assertIn("duplicate canonical provider ID", output)
                    self.assertIn("most restrictive state", output)
                    self.assertNotIn("dispatch Pool-A", output)
                    self.assertEqual(self.assets.read_text(), original)

    def test_case_variant_writes_use_canonical_provider_in_both_views(self):
        for harness in (None, "t3"):
            for command in (("status", "POOL-A", "low"),
                            ("exhaust", "POOL-A", "Try again in 2 hours", "--model", "engine-a")):
                with self.subTest(harness=harness, command=command[0]):
                    self.assets.write_text("providers:\n  - id: pool-a\n    status: ok\n")
                    self.run_orch(harness, *command, "--catalog", str(self.catalog))
                    current = self.assets.read_text()
                    self.assertEqual(current.count("  - id:"), 1)
                    self.assertIn("  - id: pool-a", current)
                    self.assertIn("low" if command[0] == "status" else "exhausted", current)

    def test_case_variant_probe_writes_canonical_provider_in_both_views(self):
        agy = self.directory / "agy"
        fixture = ROOT / "tests" / "fixtures" / "agy-usage-sample.json"
        agy.write_text(f"#!/bin/sh\ncat '{fixture}'\n")
        agy.chmod(0o755)
        for harness in (None, "t3"):
            for selector in (("--provider", "Antigravity"), ("--available", "Antigravity:gemini-4-neon")):
                with self.subTest(harness=harness, selector=selector):
                    self.assets.write_text("providers:\n  - id: antigravity\n    probe: {kind: antigravity}\n")
                    with mock.patch.dict(os.environ, {"PATH": f"{self.directory}:{os.environ['PATH']}"}):
                        self.run_orch(harness, "probe", *selector, "--catalog", str(self.catalog))
                    current = self.assets.read_text()
                    self.assertEqual(current.count("  - id:"), 1)
                    self.assertIn("  - id: antigravity", current)
                    self.assertIn("groups:", current)

    def test_followup_listing_keeps_pending_matches_and_hides_unoffered_needs(self):
        with self.assets.open("a", encoding="utf-8") as fixture:
            fixture.write(
                "followups:\n"
                "  - {kind: preferred-review, ref: EX-1, needs: family-b/T3}\n"
                "  - {kind: preferred-review, ref: EX-2, needs: engine-b/T3}\n"
                "  - {kind: preferred-review, ref: EX-3, needs: 'provider:pool-hidden/T3'}\n"
                "  - {kind: resume, ref: EX-4, needs: family-a, after: '2026-11-21T00:00:00Z'}\n"
                "  - {kind: resume, ref: EX-5, needs: '!family-b/T3', after: '2026-11-21T00:00:00Z'}\n"
            )
        for flags in ((), ("--full",)):
            result = self.run_orch("direct", "followups", *flags, "--catalog", str(self.catalog),
                                   "--available", "route-direct:engine-a,route-hidden:engine-b")
            self.assertIn("followup pending: needs family-a", result)
            self.assertIn("needs another family at T3", result)
            for hidden in ("family-b", "engine-b", "pool-hidden", "EX-1", "EX-2", "EX-3"):
                self.assertNotIn(hidden, result)
        result = self.run_orch("direct", "followups", "--catalog", str(self.catalog),
                               "--available", "route-hidden:engine-b")
        self.assertNotIn("followup pending:", result)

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
        self.assertIn("--available route-direct:engine-a", out)
        self.assertIn("board --mine '<your-thread-id>'", out)

    def test_board_masks_recognized_unavailable_labels_in_item_cells(self):
        self.directory.joinpath("catalog.local.yaml").write_text(CATALOG.read_text(encoding="utf-8"), encoding="utf-8")
        plans = self.directory / "plans"
        plans.mkdir()
        plans.joinpath("example.md").write_text(
            "# Example\n\n## Current state\n\n"
            "| ID | Item | State | Needs owner | Note |\n"
            "|---|---|---|---|---|\n"
            "| one | Compare Engine A and Engine B | pending Engine B | no | family-b engine-b |\n",
            encoding="utf-8",
        )
        out = self.run_orch("direct", "board", "--json", "--plans-dir", str(plans),
                            "--available", "route-direct:engine-a,route-hidden:engine-b")
        self.assertIn("Engine A", out)
        self.assertNotIn("Engine B", out)
        self.assertNotIn("family-b", out)
        self.assertNotIn("engine-b", out)
