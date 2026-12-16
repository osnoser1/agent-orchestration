"""Resolution policy for reviewed fixes across target merges."""

import json
import unittest

from tests._isolation import isolate_module
from tests.test_merge_update_226 import MergeFixture

setUpModule = isolate_module


class MergeResolutions(MergeFixture, unittest.TestCase):
    def test_merge_fix_parity(self):
        self.scope()
        old = self.head
        (self.checkout / "index.txt").write_text("fix before merging\n")
        self.git("commit", "-qam", "fix")
        fixed = self.git("rev-parse", "HEAD")
        self.cli("scope", "--repo", str(self.checkout), "--base", self.base, "--ref", self.ref,
                 "--author", "pool-b:engine-b@high", "--author-role", "implementer")
        _, base, merge = self.merge_update(True, old_head=fixed)
        scopes = self.ledger.read_text()
        full = (f'orch.py review-round --repo-dir {self.checkout} --ref {self.ref} --base {self.base} '
                f'--head {fixed} --implementer engine-b --catalog {self.catalog} --run-id "$REVIEW_RUN_ID" '
                '--reviewer "$REVIEWER" --from-report "$REVIEW_REPORT_FILE" --evidence "$REVIEW_EVIDENCE"')
        delta = (f'orch.py review-round --repo-dir {self.checkout} --repo example --ref {self.ref} '
                 f'--base {self.base} --head {fixed} --delta-from {old} --catalog {self.catalog} '
                 '--from-report "$REVIEW_REPORT_FILE" --resolves finding --run-id "$REVIEW_RUN_ID" '
                 '--evidence "$REVIEW_EVIDENCE" --reviewer "$REVIEWER" --implementer "$IMPLEMENTER"')
        for target, remaining, condition, retry in (
            ("security", "follow-up", "", None),
            ("data-loss", "accepted-risk", "", None),
            ("regression-vs-base", "follow-up", "", None),
            ("security", "other", "", full),
            ("security", "false-pass", "", full),
            ("security", "hang", "", full),
            ("security", "follow-up", "implementer", delta),
            ("data-loss", "follow-up", "blocked", full),
            (None, "follow-up", "", delta),
            ("security", "follow-up", "incomplete", delta),
        ):
            with self.subTest(target=target, remaining=remaining, condition=condition):
                self.ledger.write_text(scopes)
                options = json.dumps({"block_followups_before_cap": condition == "blocked"})
                self.advance_policy(f"- Repo-name: example\n- Review-options: {options}\n", base=base)
                classes = ("--finding-class", target) if target else ()
                self.record("finding", old, *classes, result="findings")
                if condition == "implementer":
                    self.cli("review-round", "--repo-dir", str(self.checkout), "--ref", self.ref,
                             "--self", "--run-id", "fix")
                args = ("--implementer", "engine-b", "--reviewer", "pool-a:engine-a@high",
                        "--delta-from", old, "--finding-class", remaining)
                if condition != "incomplete":
                    self.record("fix", fixed, *args, "--resolves", "finding", result="findings",
                                reviewer=None, rc=int(bool(retry)))
                if retry:
                    self.record("fix", fixed, *args, result="findings", reviewer=None)
                    if condition != "incomplete":
                        rows = [json.loads(line) for line in self.ledger.read_text().splitlines()]
                        rows[-1]["resolves"] = ["finding"]
                        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rows))
                output = self.record("resolution", merge, "--merge-from", f"{self.base}..{fixed}",
                                     base=base, rc=int(bool(retry)))
                if retry:
                    self.assertTrue(output.strip().endswith(retry), output)

    def test_merge_only_cannot_resolve_findings(self):
        self.configure_target('- Repo-name: example\n- Review-options: {"block_followups_before_cap": true}\n')
        self.scope()
        old, base, merge = self.merge_update(False)
        for kind in ("security", "data-loss"):
            self.record(kind, old, "--finding-class", kind, result="findings")
            refused = self.record("merge", merge, "--merge-from", f"{self.base}..{old}",
                                  "--resolves", kind, base=base, rc=1)
            self.assertIn("record a full review with orch.py review-round", refused)
        self.record("merge", merge, "--merge-from", f"{self.base}..{old}", base=base)
        self.assertIn("hold landing", self.land(risk="low", rc=3))

        (self.root / "pools.yaml").write_text("preferences: {review: {block_followups_before_cap: false}}\n")
        self.base = base
        fixed = self.advance("fix both findings after merge")
        resolves = ("--delta-from", merge, "--resolves", "security", "--resolves", "data-loss")
        refused = self.record("fix", fixed, *resolves, "--finding-class", "follow-up", result="findings", rc=1)
        self.assertIn("block_followups_before_cap is enabled", refused)
        self.assertIn("hold landing", self.land(risk="low", rc=3))
        self.record("clean", fixed, *resolves)
        self.assertIn("action: land now", self.land(risk="low"))
