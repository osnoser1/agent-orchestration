import unittest
from unittest.mock import patch

from tests._isolation import isolate_module
from tests._orch_test_support import CATALOG_PATH, orch


setUpModule = isolate_module


class RankingTest(unittest.TestCase):
    def test_zero_adjustment_keeps_precedence_and_discovery_ties(self):
        catalog = orch.load_catalog_with_local(CATALOG_PATH, orch.def_assets())
        assets = {"providers": [{"id": "preferred", "policy": "spend-first"}]}
        now = orch.get_now("2026-11-20T21:00:00Z")
        ctx = orch.RankingContext(catalog, assets, now, role="reviewer", complexity="standard", risk="low")
        available = [f"{pool}:gpt-6-2-sol" for pool in ("second", "preferred", "first")]
        with patch.object(orch, "bounded_adjustment", wraps=orch.bounded_adjustment) as adjusted:
            rows, _, _ = orch.rank_candidates(available, ctx, floor=0, floors=orch.FLOORS)
        self.assertEqual([row["provider"] for row in rows], ["preferred", "second", "first"])
        self.assertEqual(adjusted.call_count, len(available))
        for (row, context), meta in adjusted.call_args_list:
            self.assertIs(context, ctx)
            self.assertIn("key", row)
            self.assertEqual(meta, {"role": "reviewer", "complexity": "standard", "risk": "low",
                                    "cost_class": row["model"]["cost"], "pool": row["provider"]})
            adjustment = orch.bounded_adjustment(row, context, **meta)
            self.assertEqual(adjustment, (0.0, 0.0))
            self.assertTrue(all(type(part) is float for part in adjustment))
