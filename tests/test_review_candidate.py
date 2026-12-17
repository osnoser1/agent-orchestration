"""Only the immutable tree that received a full review can cover the next commit."""

import hashlib
import json
import shlex
import shutil
import tempfile
import unittest

from tests._isolation import isolate_module, run_cli
from tests.test_land_receipts import ReceiptFixture
from tests.test_retro_stack import ORCH, RetroWorkspace

setUpModule = isolate_module


class CandidateReviewTests(RetroWorkspace):
    def setUp(self):
        super().setUp()
        self.git("init", "-q")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        self.git("commit", "--allow-empty", "-m", "base")
        self.base = self.git("rev-parse", "HEAD")
        self.git("remote", "add", "origin", ".")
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

    def held(self, base=None, reason=None):
        rc, out = self.orch(*self.land, "--base", base or self.base)
        self.assertEqual(rc, 3, out)
        if reason:
            self.assertIn(reason, out)
        self.assertIn("full range", out)
        self.assertIn("review-round", out)

    def test_printed_check_rejects_delta_recorded_as_full(self):
        self.git("reset", "--mixed", "HEAD")
        (self.root / "bug").write_text("bug")
        self.git("add", "bug")
        self.git("commit", "-m", "bug")
        broken = self.git("rev-parse", "HEAD")
        rc, out = self.orch(*self.review, "--head", broken, "--run-id", "r1",
                            "--result", "findings", "--finding-class", "regression-vs-base")
        self.assertEqual(rc, 0, out)
        (self.root / "bug").write_text("half-fixed")
        self.git("add", "bug")
        rc, out = self.orch(*self.review, "--base", broken, "--head", self.git("write-tree"))
        self.assertEqual(rc, 0, out)
        self.git("commit", "-m", "partial fix")
        args, check = self.printed_check(out)
        self.assertEqual(check.returncode, 3, check.stdout + check.stderr)
        self.assertIn("hold landing", check.stdout)
        self.assertNotIn("land now", check.stdout)
        self.assertIn("--resolves r1", check.stdout)
        self.assertNotIn("--base", args)
        self.assertNotIn("--head", args)

    def printed_check(self, out):
        command = out.split("orch.py land-check ", 1)[1].splitlines()[0]
        args = shlex.split(command.replace('"$REVIEW_RISK"', "low"))
        return args, run_cli(ORCH, "land-check", *args, cwd=self.root, capture_output=True, text=True)

    def test_printed_check_in_checkout_with_spaces(self):
        with tempfile.TemporaryDirectory(prefix="repo with spaces ") as checkout:
            shutil.copytree(self.root, checkout, symlinks=True, dirs_exist_ok=True)
            rc, out = self.orch(*self.review, "--repo-dir", checkout)
            self.assertEqual(rc, 0, out)
            self.git("commit", "-m", "candidate", cwd=checkout)
            _, check = self.printed_check(out)
            self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
            self.assertIn("action: land now", check.stdout)
            self.git("commit", "--allow-empty", "-m", "extra", cwd=checkout)
            _, check = self.printed_check(out)
            self.assertEqual(check.returncode, 3, check.stdout)
            retry = shlex.split(check.stdout.split("orch.py review-round ", 1)[1])
            self.assertIn("--repo-dir", retry)
            self.assertNotIn("--repo", retry)

    def test_candidate_at_cap(self):
        self.assets.write_text("preferences: {review: {max_rounds: 1}}\n")
        rc, out = self.orch(*self.review)
        self.assertEqual(rc, 0, out)
        self.assertIn("round: 1/1", out)
        self.assertIn("git commit", out)
        self.assertIn("orch.py land-check", out)
        self.assertNotIn("--cap", out)
        self.git("commit", "-m", "candidate")
        self.assertIn("action: land now", self.orch(*self.land)[1])

    def test_uncommitted_candidate(self):
        self.record()
        for flags in ((), ("--plan",)):
            with self.subTest(flags=flags):
                rc, out = self.orch(*self.land, *flags)
                self.assertEqual(rc, 0 if flags else 3, out)
                self.assertIn("write-tree", out)
                self.assertIn(self.tree, out)
                self.assertIn("git commit", out)
                self.assertIn("orch.py land-check", out)
                self.assertNotIn("review-round", out)

    def test_replaying_after_commit_keeps_the_original_candidate_parent(self):
        self.record()
        self.git("commit", "-m", "candidate")
        self.record()
        rows = [row for row in map(json.loads, self.ledger.read_text().splitlines()) if row.get("candidate_sha256")]
        self.assertEqual([row["candidate_parent"] for row in rows], [self.parent])
        self.assertIn("land now", self.orch(*self.land)[1])

    def test_replay_after_restaging_preserves_proof_and_rejects_changed_evidence(self):
        self.record()
        original = [row for row in map(json.loads, self.ledger.read_text().splitlines()) if row.get("candidate_sha256")]
        self.git("commit", "-m", "candidate")
        self.file.write_bytes(b"next")
        self.git("add", self.file.name)
        self.record()
        for flag, value in (("--head", self.git("write-tree")), ("--evidence", "different")):
            with self.subTest(flag=flag):
                rc, out = self.orch(*self.review, flag, value)
                self.assertEqual(rc, 1, out)
                self.assertIn("use the original result and evidence for review", out)
        rows = [row for row in map(json.loads, self.ledger.read_text().splitlines()) if row.get("candidate_sha256")]
        self.assertEqual(rows, original)

    def test_recorded_after_commit(self):
        self.git("commit", "-m", "candidate")
        self.record()
        self.held(reason="recorded at the landing head")

    def test_recorded_in_another_checkout(self):
        other = self.root / "other"
        self.git("worktree", "add", "--detach", other, self.base)
        rc, out = self.orch(*self.review, "--repo-dir", other, "--repo-name", self.root.name)
        self.assertEqual(rc, 1, out)
        self.assertIn("stage the reviewed tree", out)

    def test_candidate_defers_forge_checks(self):
        rc, out = self.orch(*self.review, "--forge-state", self.root / "missing.json")
        self.assertEqual(rc, 0, out)
        self.assertNotIn("pass --forge-state", out)
        self.assertIn("CI", out)
        self.assertIn("orch.py land-check", out)

    def test_tree_brief_prints_immutable_full_diff(self):
        flags = ("review-round", "--brief", "--repo-dir", self.root, "--ref", "EX-654", "--head", self.tree)
        rc, out = self.orch(*flags, "--base", self.base)
        self.assertEqual(rc, 0, out)
        self.assertIn(f"diff {self.base} {self.tree}", out)
        self.assertIn("VERIFICATION", out)
        self.assertIn("VERDICT:", out)
        self.assertNotIn("passed CI checks:", out)
        self.assertFalse(self.ledger.exists())
        for extra in ((), ("--base", self.tree), ("--base", self.base, "--delta-from", self.parent)):
            with self.subTest(extra=extra):
                rc, out = self.orch(*flags, *extra)
                self.assertEqual(rc, 1, out)
                self.assertIn("--base", out)

    def test_replace_refs_cannot_hide_different_content(self):
        self.record()
        good = self.git("commit-tree", self.tree, "-p", self.parent, "-m", "good")
        self.file.write_bytes(b"bad")
        self.git("add", self.file.name)
        bad_tree = self.git("write-tree")
        self.git("commit", "-m", "bad")
        for original, replacement in ((self.git("rev-parse", "HEAD"), good), (bad_tree, self.tree)):
            with self.subTest(original=original):
                self.git("replace", original, replacement)
                self.assertEqual(self.git("diff", "--stat", good, "HEAD"), "")
                self.held(reason="tree differs")
                self.git("replace", "-d", original)

    def test_merge_and_root_cannot_bind(self):
        self.record()
        side = self.git("commit-tree", self.tree, "-p", self.base, "-m", "side")
        merge = self.git("commit-tree", self.tree, "-p", self.parent, "-p", side, "-m", "merge")
        root = self.git("commit-tree", self.tree, "-m", "root")
        for head in (merge, root):
            with self.subTest(head=head):
                self.git("reset", "--soft", head)
                self.held(reason="single parent")
                self.assertEqual(self.orch(*self.land)[0], 3)

    def test_root_with_trailing_parent_header_fails_ancestry(self):
        self.record()
        raw = self.root / "raw"
        ident = "Test <t@example.invalid> 1700000000 +0000"
        raw.write_text(f"tree {self.tree}\nauthor {ident}\ncommitter {ident}\nparent {self.parent}\n\nroot\n")
        root = self.git("hash-object", "-w", "--literally", "-t", "commit", "raw")
        self.git("reset", "--soft", root)
        self.assertEqual(self.git("rev-list", "--parents", "-1", "HEAD"), root)
        for extra in ((), ("--base", self.base)):
            with self.subTest(extra=extra):
                rc, out = self.orch(*self.land, *extra)
                self.assertEqual(rc, 3, out)
                self.assertNotIn("land now", out)

    def test_exact_commit_only(self):
        self.record()
        self.git("commit", "-m", "candidate")
        rc, out = self.orch(*self.land, "--base", self.base)
        self.assertEqual(rc, 0, out)
        self.assertIn("action: land now", out)
        self.git("update-ref", "refs/remotes/origin/main", self.parent)
        self.held(self.parent, "base differs")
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

    def test_candidate_never_binds_by_telemetry(self):
        self.record()
        self.git("commit", "-m", "candidate")
        rows = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        row = next(r for r in rows if r.get("candidate_sha256"))
        self.assertEqual(row["candidate_parent"], self.parent)
        for value in (None, self.base, self.parent, {"malformed": True}):
            row["checkout_head"] = value
            self.ledger.write_text("".join(json.dumps(r) + "\n" for r in rows))
            self.assertIn("land now", self.orch(*self.land)[1])
        row.pop("candidate_parent")
        row["checkout_head"] = self.parent
        self.ledger.write_text("".join(json.dumps(r) + "\n" for r in rows))
        self.held(reason="missing candidate parent proof")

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
                self.held(reason="tree differs")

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
        rc, out = self.orch(*self.review)
        self.assertEqual(rc, 1, out)
        self.assertIn("stage the reviewed tree", out)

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
        self.record("same", tree, reviewer="pool-c:engine-z@high")
        self.git("commit", "-m", "head")
        self.assertIn("scope", self.land(rc=3))
        self.scope()
        self.assertIn("select --role reviewer", self.land(rc=3))
        self.git("reset", "--soft", self.base)
        self.record("cross", tree)
        self.git("commit", "-m", "head")
        self.assertIn("review receipt: cross-family", self.land())
