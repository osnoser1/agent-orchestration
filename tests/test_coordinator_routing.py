import os
import tempfile
import unittest
from unittest.mock import patch

from tests._isolation import isolate_module
from tests._orch_test_support import orch, _Args, _write, _run, _sel, _write_anthropic_exhausted_assets, CATALOG_PATH

setUpModule = isolate_module


class TestCoordinatorRouting(unittest.TestCase):
    def test_selection_routes_only_explicit_approval_kinds(self):
        module = orch._sibling_module("orch_coordinator_routing")
        args = _Args(plan=None)
        for kind, default in (("spend", "or move to the next item if none"),
                              ("no-tier", "next item"), ("manual-reset", "next item"),
                              ("preferred", "next item")):
            with self.subTest(kind=kind), patch.object(module, "coordinator", return_value="coord-1"):
                result = module.selection(orch, args, {"action": "original", "lines": ["ask the user about colors"], "approval_kind": kind})
                self.assertIn("coordinator coord-1", result["action"])
                self.assertIn(default, result["action"])
                self.assertEqual(result["lines"], ["ask the user about colors"])
        with patch.object(module, "coordinator", return_value=None):
            result = module.selection(orch, args, {"action": "original", "lines": [], "approval_kind": "spend"})
            self.assertEqual(result["action"], "original")

    def test_manual_reset_routes_preferred_fallback_detail_without_rewriting_other_lines(self):
        routing = orch._sibling_module("orch_coordinator_routing")
        result = {"action": "manual reset", "approval_kind": "manual-reset", "approval_provider": "pool",
                  "approval_detail_index": 0, "lines": ["ASK: Ask the user once about fallback", "ask the user about colors"]}
        with patch.object(routing, "coordinator", return_value="coord-1"):
            routing.selection(orch, _Args(), result)
        self.assertIn("ask coordinator coord-1", result["lines"][0])
        self.assertEqual(result["lines"][1], "ask the user about colors")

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
                    self.assertIn("ask coordinator coord-1", out)
                    self.assertIn(default, out)
                    self.assertLessEqual(len(out.strip().splitlines()[-1]), 350)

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
            self.assertIn("ask coordinator coord-1", out)
            self.assertIn("move to the next item", out)

    def test_invalid_coordinators_and_explicit_owner_are_rejected(self):
        module = orch._sibling_module("orch_coordinator_routing")
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "child.md")
            args = _Args(assets=os.path.join(tmp, "assets.yaml"), plans_dir=tmp, plan=None)
            with patch.object(orch, "_CURRENT_HARNESS", "t3"), patch.dict(os.environ, {"T3CODE_THREAD_ID": "child-1"}):
                for target in ("<coordinator-thread-id>", "child-1", "coord-\ufffd1"):
                    with self.subTest(target=target):
                        _write(path, f"# Plan\nOwner thread: child-1\nReports to: {target}\n\n## Current state\nWorking.\n")
                        self.assertIsNone(module.coordinator(orch, args))
                _write(path, "# Plan\nOwner thread: other\nReports to: coord-1\n\n## Current state\nWorking.\n")
                args.plan = path
                self.assertIsNone(module.coordinator(orch, args))
                _write(path, "# Plan\nReports to: coord-1\n\n## Current state\nWorking.\n")
                self.assertIsNone(module.coordinator(orch, args))

    def test_plan_discovery_fails_safe_for_ambiguous_and_ineligible_plans(self):
        module = orch._sibling_module("orch_coordinator_routing")
        with tempfile.TemporaryDirectory() as tmp:
            args = _Args(assets=os.path.join(tmp, "assets.yaml"), plans_dir=tmp, plan=None)
            path = os.path.join(tmp, "child.md")
            with patch.object(orch, "_CURRENT_HARNESS", "t3"), patch.dict(os.environ, {"T3CODE_THREAD_ID": "child-1"}):
                for text in ("# Plan\nOwner thread: other\nReports to: coord-1\n\n## Current state\nWorking.\n",
                             "# Plan\nOwner thread: child-1\n\n## Current state\nWorking.\n",
                             "# Plan\nOwner thread: child-1\nReports to: coord-1\n\n## Current state\n<!-- orch:closed 2026-11-20 -->\n"):
                    _write(path, text)
                    self.assertIsNone(module.coordinator(orch, args))
                _write(path, "# Plan\nOwner thread: child-1\nReports to: coord-1\n\n## Current state\nWorking.\n")
                _write(os.path.join(tmp, "second.md"), "# Plan\nOwner thread: child-1\n\n## Current state\nWorking.\n")
                self.assertIsNone(module.coordinator(orch, args))

    def test_no_allowed_candidates_names_fallback(self):
        routing = orch._sibling_module("orch_coordinator_routing")
        with patch.object(routing, "coordinator", return_value="coord-1"):
            result = routing.selection(orch, _Args(), {"action": "original", "lines": [], "approval_kind": "spend"})
        self.assertIn("or move to the next item if none", result["action"])

    def test_select_leaves_followup_title_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets = os.path.join(tmp, "assets.yaml")
            _write_anthropic_exhausted_assets(assets)
            _write(os.path.join(tmp, "child.md"), "# Plan\nOwner thread: child-1\nReports to: coord-1\n\n## Current state\nWorking.\n")
            args = _sel(assets, "claude:claude-sonnet-5-5,antigravity:gemini-4-neon", plans_dir=tmp,
                        complexity="standard", risk="low", ui=True, ref="ask the user about colors")
            with patch.object(orch, "_CURRENT_HARNESS", "t3"), patch.dict(os.environ, {"T3CODE_THREAD_ID": "child-1"}):
                rc, out = _run(orch.select, args)
            self.assertEqual(rc, 0, out)
            self.assertIn("followup recorded: [ui-review] ask the user about colors", out)
            self.assertNotIn("ask your coordinator", out)
