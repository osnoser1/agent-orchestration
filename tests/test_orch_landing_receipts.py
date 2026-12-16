import json
from pathlib import Path
import sys
import unittest

from tests._isolation import isolate_module
from tests.test_land_receipts import ReceiptFixture

setUpModule = isolate_module


class TestLandingReceipts(ReceiptFixture, unittest.TestCase):
    def prepare_forge(self, policy):
        candidate = self.head
        self.git("checkout", "--quiet", "--detach", self.base)
        self.policy.write_text(policy)
        self.git("add", str(self.policy))
        self.git("commit", "--quiet", "-m", "base policy")
        self.base = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/remotes/origin/main", self.base)
        self.git("cherry-pick", candidate)
        self.head = self.git("rev-parse", "HEAD")
        self.range = ["--base", self.base, "--head", self.head]

        repo = "forge.example/team/example"
        self.ref = f"{repo}#7"
        self.git("remote", "set-url", "origin", f"git@forge.example:{repo.split('/', 1)[1]}.git")
        forge = self.root / "forge.json"
        forge.write_text(json.dumps(dict(repo=repo, target=self.ref, base=self.base, base_ref="main", head=self.head)))
        return forge

    def receipt_command(self, risk, *options, rc=0):
        return self.cli("land-check", "--repo", str(self.checkout), "--ref", self.ref,
                        "--target", self.ref, "--risk", risk, *options, rc=rc)

    def test_harness_scoped_exception_does_not_approve_a_receipt(self):
        forge = self.prepare_forge(
            '- Repo-name: example\n'
            '- Review-options: {"cross_family_high_risk": true, "allow_authorized_exception": true}\n'
        )
        self.scope()
        self.review("same", "pool-c", "engine-z")
        grant = dict(repo="example", ref=self.ref, base=self.base, head=self.head,
                     approval="https://example.invalid/approval/7")
        assets = Path(self.env["AGENT_ORCHESTRATION_ASSETS"])
        assets.write_text(
            "version: 1\nharnesses:\n  h1:\n    preferences:\n      review:\n        authorized_exceptions:\n"
            f"          - {json.dumps(grant)}\n"
        )
        self.env["AGENT_ORCHESTRATION_HARNESS"] = "h1"
        receipt = self.root / "receipt.json"

        out = self.receipt_command("high", "--forge-state", str(forge), "--write-receipt", str(receipt), rc=3)

        self.assertIn("record a review from outside", out)
        self.assertFalse(receipt.exists())

    def test_catalog_change_invalidates_the_receipt(self):
        forge = self.prepare_forge("- Repo-name: example\n")
        self.scope()
        self.review("cross", "pool-b", "engine-b")
        adapter = self.root / "adapter"
        adapter.write_text(
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "from pathlib import Path\n"
            "if json.load(sys.stdin)['operation'] == 'read':\n"
            f"    print(Path({str(forge)!r}).read_text())\n"
        )
        adapter.chmod(0o700)
        catalog = self.catalog.read_text()
        self.assertIn("scores: {high: 64}", catalog)
        self.catalog = self.root / "catalog.yaml"
        self.catalog.write_text(catalog)
        receipt = self.root / "receipt.json"
        options = ("--adapter", str(adapter))

        self.receipt_command("low", *options, "--write-receipt", str(receipt))
        self.catalog.write_text(catalog.replace("scores: {high: 64}", "scores: {high: 63}"))
        out = self.receipt_command("low", *options, "--receipt", str(receipt), "--operation", "queue", rc=3)

        self.assertIn("receipt does not match current policy or evidence", out)
