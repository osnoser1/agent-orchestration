"""Only the immutable tree that received a full review can cover the next commit."""

import hashlib
import json
import unittest

from tests._isolation import isolate_module
from tests.test_land_receipts import ReceiptFixture
from tests.test_retro_stack import RetroWorkspace

setUpModule = isolate_module


class CandidateReviewTests(RetroWorkspace):
    def setUp(self):
        super().setUp()
        self.git("init", "-q")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        self.git("commit", "--allow-empty", "-m", "base")
        self.base = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/remotes/origin/main", self.base)
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        self.git("commit", "--allow-empty", "-m", "parent")
        self.parent = self.git("rev-parse", "HEAD")
        self.file = self.root / "blob\nname"
        self.file.write_bytes(b"\0one")
        self.link = self.root / "link"
        self.link.symlink_to("first")
        self.git("add", self.file.name, "link")
        self.git("update-index", "--add", "--cacheinfo", f"160000,{self.base},module")
        self.tree = self.git("write-tree")
        self.review = ("review-round", "--repo-dir", self.root, "--ref", "EX-654", "--run-id", "review",
                       "--base", self.base, "--head", self.tree, "--evidence", "checks:passed", "--result", "clean")
        self.land = ("land-check", "--repo", self.root, "--ref", "EX-654", "--risk", "low")

    def record(self):
        rc, out = self.orch(*self.review)
        self.assertEqual(rc, 0, out)
        self.assertIn("candidate", out)

    def held(self, base=None):
        rc, out = self.orch(*self.land, "--base", base or self.base)
        self.assertEqual(rc, 3, out)
        self.assertIn("full range", out)
        self.assertIn("review-round", out)

    def test_exact_commit_only(self):
        self.record()
        self.held()
        self.git("commit", "-m", "candidate")
        rc, out = self.orch(*self.land, "--base", self.base)
        self.assertEqual(rc, 0, out)
        self.assertIn("action: land now", out)
        self.git("update-ref", "refs/remotes/origin/main", self.parent)
        self.held(self.parent)
        self.git("update-ref", "refs/remotes/origin/main", self.base)
        self.git("commit", "--allow-empty", "-m", "another parent")
        self.held()

    def test_manifest_covers_raw_entries_and_is_rechecked(self):
        self.record()
        digest = hashlib.sha256(f"{self.base}\0{self.tree}\0".encode())
        for path, mode, content in ((b"blob\nname", b"100644", b"\0one"), (b"link", b"120000", b"first"),
                                    (b"module", b"160000", self.base.encode())):
            digest.update(path + b"\0" + mode + hashlib.sha256(content).digest())
        rows = self.rows()
        candidate = next(row for row in rows if row["event"] == "review-round")
        self.assertEqual(candidate["candidate_sha256"], digest.hexdigest())
        self.assertTrue(candidate["dirty"])
        candidate["candidate_sha256"] = "0" * 64
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rows))
        self.git("commit", "-m", "unchanged")
        self.held()

    def test_changed_candidate(self):
        self.record()
        for change in ("byte", "mode", "gitlink", "extra", "removed", "symlink"):
            with self.subTest(change=change):
                self.git("reset", "--soft", self.parent)
                self.git("read-tree", self.tree)
                if change == "byte":
                    self.file.write_bytes(b"\0ond")
                    self.git("add", self.file.name)
                elif change == "mode":
                    self.git("update-index", "--chmod=+x", self.file.name)
                elif change == "gitlink":
                    self.git("update-index", "--cacheinfo", f"160000,{self.parent},module")
                elif change == "extra":
                    (self.root / "extra").touch()
                    self.git("add", "extra")
                elif change == "removed":
                    self.git("update-index", "--force-remove", "link")
                else:
                    self.link.unlink()
                    self.link.symlink_to("second")
                    self.git("add", "link")
                self.git("commit", "-m", change)
                self.held()

    def test_implementer_run_cannot_bind(self):
        rc, out = self.orch("review-round", "--repo-dir", self.root, "--ref", "EX-654",
                            "--self", "--run-id", "review")
        self.assertEqual(rc, 0, out)
        self.record()
        self.git("commit", "-m", "candidate")
        self.held()

    def test_index_changed_while_reviewing(self):
        self.file.write_bytes(b"concurrent edit")
        self.git("add", self.file.name)
        self.record()
        self.git("commit", "-m", "concurrent")
        self.held()

    def test_dirty_or_partial_review_cannot_bind(self):
        for flags in (("--dirty",), ("--delta-from", self.parent), ("--rebase-from", self.parent),
                      ("--merge-from", self.parent), ("--result", "findings")):
            with self.subTest(flags=flags):
                rc, out = self.orch(*self.review, *flags)
                self.assertEqual(rc, 1, out)
                self.assertIn("full clean review", out)


class CandidateReceipts(ReceiptFixture, unittest.TestCase):
    def test_binding_preserves_family_and_implementation_checks(self):
        self.git("reset", "--soft", self.base)
        tree = self.git("write-tree")
        self.record("same", tree, reviewer="pool-c:engine-a@high")
        self.git("commit", "-m", "head")
        self.assertIn("scope", self.land(rc=3))
        self.scope()
        self.assertIn("select --role reviewer", self.land(rc=3))
        self.git("reset", "--soft", self.base)
        self.record("cross", tree)
        self.git("commit", "-m", "head")
        self.assertIn("review receipt: cross-family", self.land())
