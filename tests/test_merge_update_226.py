"""Review coverage for merge-commit branch updates."""

import json
import os
import shlex
import shutil
import subprocess
import unittest

from tests._isolation import isolate_module
from tests.test_land_receipts import ReceiptFixture
from tests._orch_test_support import orch
import orch_review_ranges

setUpModule = isolate_module


class MergeUpdate(ReceiptFixture, unittest.TestCase):
    def merge_update(self, conflict):
        old_head = self.head
        self.git("checkout", "-qb", "upstream", self.base)
        target = self.checkout / ("index.txt" if conflict else "upstream.txt")
        target.write_text("b-main\n", encoding="utf-8")
        self.git("add", target.name)
        self.git("commit", "-qm", "upstream update")
        new_base = self.git("rev-parse", "HEAD")
        self.git("checkout", "-q", "--detach", old_head)
        merge = subprocess.run(["git", "-C", str(self.checkout), "merge", "--no-ff", "--no-commit", new_base],
                               env=self.env, capture_output=True, text=True)
        self.assertEqual(merge.returncode, 1 if conflict else 0, merge.stdout + merge.stderr)
        if conflict:
            (self.checkout / "index.txt").write_text("EVIL\n", encoding="utf-8")
            self.git("add", "index.txt")
        self.git("commit", "-qm", "merge upstream")
        head = self.git("rev-parse", "HEAD")
        self.range = ["--base", new_base, "--head", head]
        self.cli("scope", "--repo", str(self.checkout), "--base", new_base, "--ref", self.ref,
                 "--author", "pool-a:engine-a@high", "--author-role", "orchestrator")
        return old_head, new_base, head

    def test_rebase_evidence_cannot_hide_unpaired_merge(self):
        old, base, head = self.merge_update(True)
        with self.assertRaisesRegex(ValueError, "merge"):
            orch_review_ranges._range_diff_pair(orch, str(self.checkout), (self.base, old), (base, head))

    def test_conflict_resolution_needs_review_bound_to_merge(self):
        self.scope()
        self.review("approved", "pool-b", "engine-b")
        old, base, head = self.merge_update(True)
        self.assertIn("--merge-from", self.land(risk="low", rc=3))
        rejected = self.cli("review-round", "--repo-dir", str(self.checkout), "--ref", self.ref,
                            "--run-id", "bad-rebase", "--result", "clean", "--evidence", "checks:green",
                            "--base", base, "--head", head, "--rebase-from", f"{self.base}..{old}",
                            "--implementer", "engine-a", "--reviewer", "pool-b:engine-b@high", rc=1)
        self.assertIn("merge", rejected)
        self.record("merge-review", head, "--merge-from", f"{self.base}..{old}", base=base)
        self.assertIn("action: land now", self.land(risk="low"))

    def test_clean_automatic_merge_needs_no_new_review(self):
        self.scope()
        self.review("approved", "pool-b", "engine-b")
        self.merge_update(False)
        self.assertIn("action: land now", self.land(risk="low"))

    def test_merge_with_unrelated_manual_edit_requires_resolution_review(self):
        self.scope()
        self.review("approved", "pool-b", "engine-b")
        old, base, _ = self.merge_update(False)
        (self.checkout / "index.txt").write_text("unreviewed change\n", encoding="utf-8")
        self.git("commit", "--amend", "-qam", "merge upstream")
        head = self.git("rev-parse", "HEAD")
        self.range = ["--base", base, "--head", head]
        self.cli("scope", "--repo", str(self.checkout), "--base", base, "--ref", self.ref,
                 "--author", "pool-a:engine-a@high", "--author-role", "orchestrator")
        self.assertIn("--merge-from", self.land(risk="low", rc=3))
        self.record("resolution", head, "--merge-from", f"{self.base}..{old}", base=base)
        self.assertIn("action: land now", self.land(risk="low"))

    def test_clean_merge_with_changed_patch_needs_no_new_review(self):
        self.git("reset", "--hard", self.base)
        lines = [f"line {n}\n" for n in range(30)]
        (self.checkout / "index.txt").write_text("".join(lines), encoding="utf-8")
        self.git("commit", "-qam", "new base")
        self.base = self.git("rev-parse", "HEAD")
        lines[0] = "PR change\n"
        (self.checkout / "index.txt").write_text("".join(lines), encoding="utf-8")
        self.git("commit", "-qam", "PR change")
        self.head = self.git("rev-parse", "HEAD")
        self.range = ["--base", self.base, "--head", self.head]
        self.scope()
        self.review("approved", "pool-b", "engine-b")
        old = self.head
        self.git("checkout", "-qb", "upstream", self.base)
        lines[0] = "line 0\n"
        lines[3] = "upstream change\n"
        (self.checkout / "index.txt").write_text("".join(lines), encoding="utf-8")
        self.git("commit", "-qam", "upstream")
        base = self.git("rev-parse", "HEAD")
        self.git("checkout", "-q", "--detach", old)
        self.git("merge", "--no-ff", "-qm", "merge", base)
        head = self.git("rev-parse", "HEAD")
        self.range = ["--base", base, "--head", head]
        self.assertNotEqual(orch._review_patch_id(str(self.checkout), self.base, old),
                            orch._review_patch_id(str(self.checkout), base, head))
        self.cli("scope", "--repo", str(self.checkout), "--base", base, "--ref", self.ref,
                 "--author", "pool-a:engine-a@high", "--author-role", "orchestrator")
        self.assertIn("action: land now", self.land(risk="low"))

    def test_late_predecessor_finding_survives_merge_resolution_review(self):
        self.scope()
        self.review("approved", "pool-b", "engine-b")
        old, base, head = self.merge_update(True)
        self.record("merge-review", head, "--merge-from", f"{self.base}..{old}", base=base)
        self.record("late", old, "--finding-class", "security", result="findings")
        self.assertIn("late", self.land(risk="low", rc=3))

    def test_merge_resolution_review_rejects_unrelated_head(self):
        self.scope()
        self.review("approved", "pool-b", "engine-b")
        old, base, head = self.merge_update(True)
        self.git("commit", "--allow-empty", "-qm", "later commit")
        later = self.git("rev-parse", "HEAD")
        self.cli("scope", "--repo", str(self.checkout), "--base", base, "--ref", self.ref,
                 "--author", "pool-a:engine-a@high", "--author-role", "orchestrator")
        rejected = self.cli("review-round", "--repo-dir", str(self.checkout), "--ref", self.ref,
                            "--run-id", "wrong", "--result", "clean", "--evidence", "checks:green",
                            "--base", base, "--head", later, "--merge-from", f"{self.base}..{old}",
                            "--implementer", "engine-a", "--reviewer", "pool-b:engine-b@high", rc=1)
        self.assertIn("--merge-from", rejected)

    def assert_submodule_resolution_needs_review(self, ignore):
        self.git("reset", "--hard", self.base)
        config = '[submodule "sub"]\n\tpath = sub\n\turl = https://example.invalid/sub.git\n'
        if ignore == "gitmodules":
            config += "\tignore = all\n"
        (self.checkout / ".gitmodules").write_text(config, encoding="utf-8")
        self.git("add", ".gitmodules")
        self.git("update-index", "--add", "--cacheinfo", "160000," + "1" * 40 + ",sub")
        self.git("commit", "-qm", "base with gitlink")
        self.base = self.git("rev-parse", "HEAD")
        (self.checkout / "index.txt").write_text("PR change\n", encoding="utf-8")
        self.git("commit", "-qam", "PR change")
        old = self.git("rev-parse", "HEAD")
        self.head = old
        self.range = ["--base", self.base, "--head", old]
        self.scope()
        self.review("approved", "pool-b", "engine-b")
        self.git("checkout", "-q", "--detach", self.base)
        (self.checkout / "upstream.txt").write_text("upstream\n", encoding="utf-8")
        self.git("add", "upstream.txt")
        self.git("commit", "-qm", "upstream")
        base = self.git("rev-parse", "HEAD")
        self.git("checkout", "-q", "--detach", old)
        self.git("merge", "--no-ff", "--no-commit", base)
        self.git("update-index", "--add", "--cacheinfo", "160000," + "2" * 40 + ",sub")
        self.git("commit", "-qm", "merge with gitlink resolution")
        head = self.git("rev-parse", "HEAD")
        if ignore != "gitmodules":
            self.git("config", ignore, "all")
        self.range = ["--base", base, "--head", head]
        self.cli("scope", "--repo", str(self.checkout), "--base", base, "--ref", self.ref,
                 "--author", "pool-a:engine-a@high", "--author-role", "orchestrator")
        action = self.land(risk="low", rc=3).splitlines()[-1]
        command = action.split(" with ", 1)[1].split("; record with ", 1)[0]
        shown = subprocess.run(shlex.split(command), cwd=self.checkout, env=self.env,
                               capture_output=True, text=True, check=True).stdout
        self.assertIn("--ignore-submodules=none", command)
        self.assertIn("--submodule=short", command)
        self.assertIn("diff --git a/sub b/sub", shown)
        self.assertIn("2" * 40, shown)
        self.record("resolution", head, "--merge-from", f"{self.base}..{old}", base=base)
        self.assertIn("action: land now", self.land(risk="low"))

    def test_gitmodules_cannot_hide_gitlink_resolution(self):
        self.assert_submodule_resolution_needs_review("gitmodules")

    def test_diff_config_cannot_hide_gitlink_resolution(self):
        self.assert_submodule_resolution_needs_review("diff.ignoreSubmodules")

    def test_submodule_config_cannot_hide_gitlink_resolution(self):
        self.assert_submodule_resolution_needs_review("submodule.sub.ignore")

    def test_old_git_holds_with_upgrade_instruction(self):
        self.scope()
        self.review("approved", "pool-b", "engine-b")
        self.merge_update(True)
        fakebin = self.root / "fakebin"
        fakebin.mkdir()
        executable = fakebin / "git"
        executable.write_text(
            '#!/bin/sh\n'
            'if [ "$1" = "--version" ]; then echo "git version 2.35.8"; exit 0; fi\n'
            'case " $* " in *" --remerge-diff "*) echo "unknown option" >&2; exit 129;; esac\n'
            f'exec {shlex.quote(shutil.which("git"))} "$@"\n', encoding="utf-8")
        executable.chmod(0o755)
        self.env["PATH"] = str(fakebin) + os.pathsep + self.env["PATH"]
        action = self.land(risk="low", rc=3)
        self.assertIn("2.36", action)
        self.assertIn("upgrade", action)
        self.assertIn("hold landing", action)
        self.assertNotIn("record with", action)

    def test_merge_from_has_its_own_help_entry(self):
        help_text = self.cli("review-round", "--help")
        self.assertRegex(help_text, r"(?m)^\s+--merge-from\s+SHA\|BASE\.\.HEAD\s")
        self.assertLessEqual(len(help_text.splitlines()), 25)

    def test_late_finding_blocks_delta_at_resolution_layer(self):
        old = self.head
        self.record("original", old)
        current = self.advance("Update the index")
        self.record("full-current", current)
        self.record("late", old, "--finding-class", "security", result="findings")
        self.record("delta", current, "--delta-from", old)
        rows = [(n, row) for n, row in enumerate(
            (json.loads(line) for line in self.ledger.read_text().splitlines()), 1)
                if row.get("event") == "review-round"]
        delta = [(n, row) for n, row in rows if row.get("run_id") == "delta"]
        with self.assertRaisesRegex(ValueError, r"--resolves late"):
            orch_review_ranges._landing_delta_reviews(orch, rows, delta, orch._review_options({}, {}), {})
        self.record("resolved", current, "--delta-from", old, "--resolves", "late")
        self.assertIn("action: land now", self.land(risk="low"))

    def test_late_finding_on_predecessor_is_not_resolved_by_clean_delta(self):
        original = self.head
        self.record("original", original)
        current = self.advance("Update the index")
        self.record("full-current", current)
        self.record("late", original, "--finding-class", "security", result="findings")
        self.record("delta", current, "--delta-from", original)
        self.assertIn("late", self.land(risk="low", rc=3))
