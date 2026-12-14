import json
from pathlib import Path
import unittest

from tests._isolation import isolate_module
from tests.test_land_receipts import ReceiptFixture

setUpModule = isolate_module


class ReviewReportCompatibility(ReceiptFixture, unittest.TestCase):
    def test_historical_report_with_fragment_keeps_high_risk_landable(self):
        self.scope()
        self.review("cross", "pool-b", "engine-b")
        rows = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        for row in rows:
            if row.get("event") == "review-round":
                row["report"] = "https://github.com/o/r/pull/1#pullrequestreview-123"
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rows))
        self.assertTrue(self.land().endswith("action: land now\n"))

    def test_authorized_exception_fragment_remains_valid_for_check_and_landing(self):
        self.scope()
        self.review("same", "pool-c", "engine-a-review")
        self.policy.write_text('- Repo-name: example\n- Review-options: {"cross_family_high_risk": true, "allow_authorized_exception": true}\n')
        approval = {"repo": "example", "ref": self.ref, "base": self.base, "head": self.head,
                    "approval": "https://github.com/o/r/pull/1#issuecomment-9"}
        Path(self.env["AGENT_ORCHESTRATION_ASSETS"]).write_text(
            "version: 1\npreferences:\n  review:\n    authorized_exceptions:\n      - " + json.dumps(approval) + "\n")
        self.cli("check")
        self.assertIn("review receipt: authorized exception", self.land())
