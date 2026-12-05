import unittest

from tests.test_orch import orch


class ReviewBriefTests(unittest.TestCase):
    def render(self, rows=(), paths=(), base="a" * 40):
        return "\n".join(orch._review_brief_scope(base, "c" * 40, rows, paths))

    def test_new_item(self):
        self.assertIn("Full review", self.render())

    def test_delta_with_prior_report(self):
        previous = dict(base="a" * 40, head="b" * 40, run_id="round-1",
                        result="findings", report="https://example.org/findings")
        brief = self.render([previous])
        self.assertIn(previous["head"] + ".." + "c" * 40, brief)
        self.assertIn("Verify fixed", brief)
        self.assertIn(previous["report"], brief)

    def test_rebase(self):
        previous = dict(base="a" * 40, head="b" * 40, run_id="round-1", result="findings")
        brief = self.render([previous], base="d" * 40)
        self.assertIn(f"git range-diff {previous['base']}..{previous['head']} " + "d" * 40 + ".." + "c" * 40, brief)

    def test_high_risk(self):
        rules = [{"kind": "glob", "value": "db/**"}, {"kind": "source", "value": "untouched.py"}]
        regular = {"README.md": ":100644 100644"}
        risky = {**regular, "db/schema.sql": ":100644 100644"}
        self.assertNotIn("High risk", self.render(paths=orch._review_risky_paths(regular, rules)))
        self.assertIn("High risk paths touched: db/schema.sql",
                      self.render(paths=orch._review_risky_paths(risky, rules)))
