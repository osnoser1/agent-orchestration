"""Dry-run slice selection contract."""
import importlib.util
import json
import subprocess
import sys
import pathlib
import unittest

PATH = pathlib.Path(__file__).resolve().parents[1] / "skills/agent-orchestration/scripts/orch_slice_resolver.py"
spec = importlib.util.spec_from_file_location("slice_resolver", PATH)
resolver = importlib.util.module_from_spec(spec)
spec.loader.exec_module(resolver)


class SliceResolverTest(unittest.TestCase):
    def test_matrix(self):
        cases = [
            ("B1 absent", None, [], True, "native", "default"),
            ("B1 empty", {}, [], True, "native", "default"),
            ("B2", {"A": "node"}, [], True, "node", "override"),
            ("B3", {"A": "native"}, [], True, "native", "override"),
            ("B5", {"A": "native"}, ["A"], True, "node", "node_slices"),
            ("B6", {"A": "native"}, [], False, "node", "unavailable"),
        ]
        for name, overrides, excluded, available, runtime, reason in cases:
            with self.subTest(name=name):
                decisions, warnings = resolver.resolve_slices(overrides, excluded, available, ["A", "B", "C"])
                self.assertEqual(decisions["A"]["runtime"], runtime)
                self.assertIn(reason, decisions["A"]["reason"])
                self.assertEqual(warnings, [])
                self.assertEqual(decisions["B"]["runtime"], "native" if available else "node")

    def test_invalid_entries_and_mixed_batch(self):
        decisions, warnings = resolver.resolve_slices(
            {"A": "node", "B": "native", "C": "bad", "unknown": "node"},
            ["B"], True, ["A", "B", "C"])
        self.assertEqual([decisions[s]["runtime"] for s in "ABC"], ["node", "node", "native"])
        self.assertEqual(len(warnings), 2)
        self.assertTrue(any("remove preferences.runtime.slice_overrides['C']" in w for w in warnings))
        self.assertTrue(any("remove preferences.runtime.slice_overrides['unknown']" in w for w in warnings))
        self.assertEqual((decisions, warnings), resolver.resolve_slices(
            {"unknown": "node", "C": "bad", "B": "native", "A": "node"}, ["B"], True, ["A", "B", "C"]))

    def test_invalid_map(self):
        for value in ([], "node", 7):
            with self.subTest(value=value):
                decisions, warnings = resolver.resolve_slices(value, [], True, ["A"])
                self.assertEqual(decisions["A"]["runtime"], "native")
                self.assertEqual(len(warnings), 1)
                self.assertIn("remove preferences.runtime.slice_overrides", warnings[0])

    def test_diagnostic_reads_assets(self):
        request = {"assets": {"preferences": {"runtime": {"slice_overrides": {"A": "native"}}}},
                   "node_slices": ["A"], "native_available": True, "slices": ["A", "B"]}
        result = subprocess.run([sys.executable, str(PATH)], input=json.dumps(request),
                                text=True, capture_output=True, check=True)
        data = json.loads(result.stdout)
        self.assertEqual(data["decisions"]["A"]["runtime"], "node")
        self.assertEqual(data["decisions"]["B"]["runtime"], "native")
        self.assertEqual(data["warnings"], [])
