import os
import tempfile
import unittest
from unittest.mock import patch

from tests._isolation import isolate_module
from tests._orch_test_support import orch, _Args, _write, _run, _sel, _write_anthropic_exhausted_assets, CATALOG_PATH

setUpModule = isolate_module


class TestCoordinatorRouting(unittest.TestCase):
    def test_routing_each_approval_and_ambiguity(self):
        module = orch._sibling_module("orch_coordinator_routing")
        samples = [
            ("ask the user once (only emergency models or efforts are higher)", "highest tier"),
            ("ask the user once (only emergency or pay-per-use models remain)", "highest tier"),
            ("ask the user once before switching the orchestrator's provider", "current provider"),
            ("ask the user before the provider switch", "current provider"),
            ("ask the user once (current rung has no rated score)", "next item"),
            ("no tier match: ask the user", "next item"),
            ("ask the user once to apply the manual reset", "next item"),
            ("ask the user once (preferred model exhausted)", "next item"),
        ]
        for line, default in samples:
            with self.subTest(line=line):
                self.assertEqual(module.route_approval(line, None), line)
                routed = module.route_approval(line, "coord-1")
                self.assertIn("your coordinator coord-1", routed)
                self.assertIn(default, routed)
                self.assertIn("record", routed)
                self.assertIn("irreversible or outward-facing", routed)

    def test_find_coordinator_from_current_thread_and_explicit_plan(self):
        module = orch._sibling_module("orch_coordinator_routing")
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "child.md")
            _write(path, "# Plan\n\nOwner thread: child-1\nReports to: coord-1\n\n## Current state\nWorking.\n")
            args = _Args(assets=os.path.join(tmp, "assets.yaml"), plans_dir=tmp, plan=None)
            with patch.object(orch, "_CURRENT_HARNESS", "t3"), patch.dict(os.environ, {"T3CODE_THREAD_ID": "child-1"}):
                self.assertEqual(module.coordinator(orch, args), "coord-1")
                args.plan = path
                self.assertEqual(module.coordinator(orch, args), "coord-1")

    def test_escalate_routes_emergency_unrated_and_provider_switch(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets = os.path.join(tmp, "assets.yaml")
            _write(assets, "version: 1\nproviders:\n  - id: claude\n  - id: codex\n  - id: antigravity\n")
            _write(os.path.join(tmp, "child.md"), "# Plan\nOwner thread: child-1\nReports to: coord-1\n\n## Current state\nWorking.\n")
            cases = [
                ("claude:claude-opus-5-5@xhigh", "claude:claude-opus-5-5", "implementer", "highest tier"),
                ("codex:gpt-6-2-astra@xhigh", "codex:gpt-6-2-astra,codex:gpt-6-luna", "implementer", "next item"),
                ("antigravity:gemini-4-argon@high", "antigravity:gemini-4-argon,codex:gpt-6-2-sol", "orchestrator", "current provider"),
            ]
            for current, available, role, default in cases:
                args = _Args(assets=assets, plans_dir=tmp, plan=None, catalog=CATALOG_PATH, ledger=os.path.join(tmp, "ledger"),
                             role=role, ref="item", current=current, cause="rework", available=available,
                             complexity="standard", risk="low", coordination=2, dry_run=True, now="2026-11-20T21:00:00Z")
                with self.subTest(current=current), patch.object(orch, "_CURRENT_HARNESS", "t3"), patch.dict(os.environ, {"T3CODE_THREAD_ID": "child-1"}):
                    rc, out = _run(orch.escalate_cmd, args)
                    self.assertEqual(rc, 3, out)
                    self.assertIn("ask your coordinator coord-1", out)
                    self.assertIn(default, out)

    def test_select_routes_preferred_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets = os.path.join(tmp, "assets.yaml")
            _write_anthropic_exhausted_assets(assets, ui_fallback="ask")
            _write(os.path.join(tmp, "child.md"), "# Plan\nOwner thread: child-1\nReports to: coord-1\n\n## Current state\nWorking.\n")
            args = _sel(assets, "claude:claude-sonnet-5-5,antigravity:gemini-4-neon", plans_dir=tmp,
                        complexity="standard", risk="low", ui=True, ref=None)
            with patch.object(orch, "_CURRENT_HARNESS", "t3"), patch.dict(os.environ, {"T3CODE_THREAD_ID": "child-1"}):
                rc, out = _run(orch.select, args)
            self.assertEqual(rc, 3, out)
            self.assertIn("ask your coordinator coord-1", out)
            self.assertIn("move to the next item", out)
