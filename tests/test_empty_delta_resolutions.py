"""Block empty deltas from resolving findings without evidence."""

import json
import shlex
import unittest

from tests._isolation import isolate_module
from tests.test_merge_update_226 import MergeFixture

setUpModule = isolate_module


class EmptyDeltaResolutions(MergeFixture, unittest.TestCase):
    def test_empty_delta_cannot_resolve_blocking_findings(self):
        self.scope()
        old, base, merge = self.merge_update(True)
        blocking = ("security", "data-loss", "regression-vs-base")
        nonblocking = ("follow-up", "accepted-risk")
        for finding in (*blocking, *nonblocking):
            self.record(finding, merge, "--finding-class", finding, base=base, result="findings")
        self.git("commit", "--allow-empty", "-qm", "metadata only")
        head = self.git("rev-parse", "HEAD")
        before = self.ledger.read_text()
        for finding in blocking:
            with self.subTest(finding=finding):
                held = self.record("empty", head, "--delta-from", merge, "--resolves", finding, base=base, rc=1)
                action = held.splitlines()[-1]
                self.assertTrue(action.startswith("action: "))
                self.assertIn(f"--head {merge} --merge-from {self.base}..{old}", action)
                self.assertEqual(before, self.ledger.read_text())
        for finding in nonblocking:
            self.record(f"{finding}-fixed", head, "--delta-from", merge, "--resolves", finding, base=base)
        fixed = self.advance("fix after merge")
        for finding in blocking:
            self.record(f"{finding}-fixed", fixed, "--delta-from", merge, "--resolves", finding, base=base)
        rows = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        for finding in (*blocking, *nonblocking):
            self.assertIn([finding], [row.get("resolves") for row in rows])

    def test_landing_ignores_legacy_empty_delta_resolution(self):
        self.scope()
        self.record("finding", self.head, "--finding-class", "security", result="findings")
        old, base, merge = self.merge_update(True)
        self.git("commit", "--allow-empty", "-qm", "metadata only")
        head = self.git("rev-parse", "HEAD")
        self.range = ["--base", base, "--head", head]
        self.cli("scope", "--repo", str(self.checkout), "--base", base, "--ref", self.ref,
                 "--author", "pool-a:engine-a@high", "--author-role", "orchestrator")
        self.assertIn("outside review", self.record("unsupported", head, "--resolves", "finding", base=base, rc=1))
        self.record("predecessor", merge, "--merge-from", f"{self.base}..{old}", base=base)
        self.record("empty", head, "--delta-from", merge, base=base)
        rows = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        rows[-1]["resolves"] = ["finding"]
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rows))
        self.assertIn("finding", self.land(risk="low", rc=3))
        action = self.record("retry", head, "--delta-from", merge, "--resolves", "finding",
                             base=base, rc=1).splitlines()[-1]
        self.assertIn(f"--head {merge} --merge-from {self.base}..{old}", action)
        values = {"$IMPLEMENTER": "engine-a", "$REVIEWER": "pool-b:engine-b@high",
                  "$REVIEW_RESULT": "clean", "$REVIEW_EVIDENCE": "checks:green",
                  "$REVIEW_REPORT_FILE": str(self.root / "report.md")}
        (self.root / "report.md").write_text("VERDICT: clean\n")
        merge_action, full = action.split("; then verify the fixes with a full review: ")
        for command, run in ((merge_action.split("; record with ")[1], "merge-review"), (full, "full-review")):
            args = [values.get(arg, arg) if arg != "$REVIEW_RUN_ID" else run for arg in shlex.split(command)[2:]]
            self.assertIn("action: review complete", self.cli("review-round", *args))
        self.assertIn("action: land now", self.land(risk="low"))
