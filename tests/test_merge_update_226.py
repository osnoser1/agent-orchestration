"""Review coverage for merge-commit branch updates."""

import json
import os
import shlex
import shutil
import subprocess
import unittest

from tests._isolation import isolate_module, run_orch
from tests.test_land_receipts import ReceiptFixture, SKILL
from tests._orch_test_support import orch
import orch_review_inputs

setUpModule = isolate_module


class MergeFixture(ReceiptFixture):
    def setUp(self):
        super().setUp()
        self.review_limit(12)

    def merge_update(self, conflict, *, old_head=None, old_base=None, evil=False, scope=True, upstream="b-main"):
        old_head = old_head or self.head
        self.git("checkout", "-q", "--detach", old_base or self.base)
        target = self.checkout / ("index.txt" if conflict else f"upstream-{old_base or self.base}.txt")
        target.write_text(upstream + "\n", encoding="utf-8")
        self.git("add", target.name)
        self.git("commit", "-qm", "upstream update")
        new_base = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/remotes/origin/main", new_base)
        self.git("checkout", "-q", "--detach", old_head)
        merge = subprocess.run(["git", "-C", str(self.checkout), "merge", "--no-ff", "--no-commit", new_base],
                               env=self.env, capture_output=True, text=True)
        self.assertEqual(merge.returncode, 1 if conflict else 0, merge.stdout + merge.stderr)
        if conflict:
            (self.checkout / "index.txt").write_text("EVIL\n", encoding="utf-8")
            self.git("add", "index.txt")
        if evil:
            (self.checkout / "review-check.txt").write_text("checked during merge\n")
            self.git("add", "review-check.txt")
        self.git("commit", "-qm", "merge upstream")
        head = self.git("rev-parse", "HEAD")
        self.range = ["--base", new_base, "--head", head]
        if scope:
            self.cli("scope", "--repo", str(self.checkout), "--base", new_base, "--ref", self.ref,
                     "--author", "pool-a:engine-a@high", "--author-role", "orchestrator")
        return old_head, new_base, head


class MergeUpdate(MergeFixture, unittest.TestCase):
    def start_chain(self):
        self.scope()
        self.review("approved", "pool-b", "engine-b")
        return self.merge_update(False, scope=False)

    def test_evil_merge_after_automatic_merge_needs_exact_resolution_review(self):
        old, base1, first = self.start_chain()
        _, base2, evil = self.merge_update(False, old_head=first, old_base=base1, evil=True)
        action = self.land(risk="low", rc=3).splitlines()[-1]
        self.assertIn(f"{evil} --; record with", action)
        self.assertIn(f"--head {evil} --merge-from {self.base}..{old}", action)
        self.record("approved-resolution", evil, "--merge-from", f"{self.base}..{old}", base=base2)
        self.assertIn(f"advisory: chained merge {evil}", self.land(risk="low"))

    def test_review_round_recovers_from_an_unreviewed_merge_prefix(self):
        self.scope()
        self.review("approved", "pool-b", "engine-b")
        old, base, evil = self.merge_update(False, evil=True, scope=False)
        _, latest, head = self.merge_update(False, old_head=evil, old_base=base, scope=False)
        output = self.record("retry", head, "--merge-from", f"{self.base}..{old}", base=latest, rc=1)
        self.assertIn(f"advisory: review merge resolution {evil} before recording {head}", output)
        self.assertIn(f"action: review the full range {latest}..{head} and record it with: orch.py review-round", output)

    def test_two_automatic_merges_reuse_original_scope_and_record_one_audit_row(self):
        old, base, first = self.start_chain()
        self.assertIn(f"advisory: chained merge {first}", self.land())
        _, _, second = self.merge_update(False, old_head=first, old_base=base, scope=False)
        for _ in range(2):
            output = self.land()
            for sha in (first, second):
                self.assertIn(f"advisory: chained merge {sha}", output)
        rows = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        self.assertEqual([r["run_id"] for r in rows if r["event"] == "review-round"], ["approved"])
        audit = [r for r in rows if r["event"] == "merge-review-chain" and r["head"] == second]
        self.assertEqual(len(audit), 1)
        self.assertEqual(audit[0]["merges"], [first, second])
        self.assertEqual(audit[0]["review_head"], old)

    def test_declared_base_must_match_the_last_merged_base(self):
        _, base, head = self.start_chain()
        for count in (1, 2):
            with self.subTest(merges=count):
                self.git("checkout", "-q", "--detach", base)
                self.git("commit", "--allow-empty", "-qm", f"upstream after merge {count}")
                newer = self.git("rev-parse", "HEAD")
                self.git("update-ref", "refs/remotes/origin/main", newer)
                self.git("checkout", "-q", "--detach", head)
                self.range = ["--base", newer, "--head", head]
                output = self.land(risk="low", rc=3)
                actions = [line for line in output.splitlines() if line.startswith("action:")]
                self.assertEqual(len(actions), 1)
                self.assertIn(base, actions[0])
                self.assertIn(newer, actions[0])
                self.assertEqual(actions[0], output.splitlines()[-1])
                self.assertIn(head, actions[0])
                self.assertIn(f"git -C {self.checkout} merge --no-edit --no-ff {newer} && "
                              f"git -C {self.checkout} push && orch.py land-check", actions[0])
                self.assertIn(f"--repo {self.checkout} --ref {self.ref} --risk low --base {newer}", actions[0])
                self.assertIn(f"--catalog {self.catalog}", actions[0])
                self.assertNotIn("--head", actions[0])
                self.assertNotIn("git merge-base", output)
                self.assertNotIn("advisory:", output)
                self.assertNotIn("merge-review-chain", self.ledger.read_text())
            if count == 1:
                _, base, head = self.merge_update(False, old_head=head, old_base=base, scope=False)

        rerun = shlex.split(actions[0].rsplit(" && ", 1)[1])
        self.git("merge", "--no-edit", "--no-ff", newer)
        rc, output = run_orch(orch, str(SKILL / "scripts/orch.py"), rerun[1:], self.root, self.env)
        self.assertEqual(rc, 0, output)
        self.assertTrue(output.endswith("action: land now\n"), output)

    def test_declared_base_already_contained_requires_full_range_review(self):
        self.scope()
        self.review("approved", "pool-b", "engine-b")
        self.git("checkout", "-q", "--detach", self.base)
        self.git("commit", "--allow-empty", "-qm", "earlier upstream")
        earlier = self.git("rev-parse", "HEAD")
        _, base, first = self.merge_update(False, old_head=self.head, old_base=earlier, scope=False)
        tree = self.git("rev-parse", f"{first}^{{tree}}")
        head = self.git("commit-tree", tree, "-p", first, "-p", earlier, "-m", "merge earlier upstream")
        self.git("checkout", "-q", "--detach", head)
        self.range = ["--base", base, "--head", head]
        output = self.land(risk="low", rc=3)
        action = output.splitlines()[-1]
        self.assertIn(f"merge {head} incorporated base {earlier}", action)
        self.assertIn(f"review the full range {base}..{head} with orch.py review-round", action)
        self.assertIn(f"--base {base} --head {head}", action)
        self.assertNotIn("advisory:", output)
        self.cli("scope", "--repo", str(self.checkout), "--base", base, "--ref", self.ref,
                 "--author", "pool-a:engine-a@high", "--author-role", "orchestrator")
        self.record("full-review", head, base=base)
        self.assertIn("action: land now", self.land(risk="low"))

    def test_scope_of_audit_row_uses_canonical_base_sha(self):
        _, base, _ = self.start_chain()
        self.land(risk="low")
        self.range[1] = base.upper()
        self.land(risk="low")
        rows = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        self.assertEqual([r["base"] for r in rows if r["event"] == "merge-review-chain"], [base])

    def union_merge(self):
        self.git("checkout", "-q", "--detach", self.base)
        (self.checkout / ".gitattributes").write_text("index.txt merge=union\n")
        self.git("add", ".gitattributes")
        self.git("commit", "-qm", "configure union merge driver")
        self.base = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/remotes/origin/main", self.base)
        self.git("cherry-pick", self.head)
        self.head = self.git("rev-parse", "HEAD")
        self.range = ["--base", self.base, "--head", self.head]
        self.scope()
        self.review("approved", "pool-b", "engine-b")
        self.git("checkout", "-q", "--detach", self.base)
        (self.checkout / "index.txt").write_text("upstream\n")
        self.git("commit", "-qam", "conflicting upstream change")
        base = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/remotes/origin/main", base)
        self.git("checkout", "-q", "--detach", self.head)
        self.git("merge", "--no-ff", "-qm", "union merge", base)
        head = self.git("rev-parse", "HEAD")
        self.assertEqual(self.git("show", "--remerge-diff", "--format=", head), "")
        self.range = ["--base", base, "--head", head]
        return base, head

    def test_union_merge_driver_cannot_hide_a_content_conflict(self):
        base, head = self.union_merge()
        action = self.land(risk="low", rc=3).splitlines()[-1]
        self.assertIn(head, action)
        self.assertIn("conflict", action)
        self.assertIn(f"--base {base} --head {head}", action)
        self.assertNotIn("merge-review-chain", self.ledger.read_text())

    def test_review_round_recovers_from_union_conflict_in_merge_prefix(self):
        base, union = self.union_merge()
        _, latest, head = self.merge_update(False, old_head=union, old_base=base, scope=False)
        before = self.ledger.read_text()
        lines = self.record("retry", head, "--merge-from", f"{self.base}..{self.head}",
                            base=latest, rc=1).splitlines()
        self.assertEqual([line for line in lines if line.startswith("action:")], [lines[-1]])
        self.assertTrue(any(line.startswith("advisory: merge-tree found conflicts") and union in line for line in lines))
        self.assertIn(f"review the full range {latest}..{head}", lines[-1])
        self.assertIn("orch.py review-round ", lines[-1])
        self.assertIn(f"--base {latest} --head {head}", lines[-1])
        self.assertIn('--from-report "$REVIEW_REPORT_FILE"', lines[-1])
        self.assertNotIn("--merge-from", lines[-1])
        self.assertEqual(self.ledger.read_text(), before)

    def suppress_remerge_diff(self):
        fakebin = self.root / "fakebin"
        fakebin.mkdir()
        fakegit = fakebin / "git"
        fakegit.write_text(
            '#!/bin/sh\ncase " $* " in *" --remerge-diff "*) exit 0;; esac\n'
            f'exec {shlex.quote(shutil.which("git"))} "$@"\n', encoding="utf-8")
        fakegit.chmod(0o755)
        self.env["PATH"] = str(fakebin) + os.pathsep + self.env["PATH"]

    def test_empty_git_show_cannot_hide_a_merge_tree_mismatch(self):
        self.scope()
        self.review("approved", "pool-b", "engine-b")
        _, base, head = self.merge_update(False, evil=True)
        self.suppress_remerge_diff()
        self.assertEqual(self.git("show", "--remerge-diff", "--format=", head), "")
        action = self.land(risk="low", rc=3).splitlines()[-1]
        self.assertIn(head, action)
        self.assertIn("does not match tree", action)
        self.assertIn(f"--base {base} --head {head}", action)
        self.assertNotIn("merge-review-chain", self.ledger.read_text())

    def test_landing_revalidates_a_stored_merge_review_without_advisory(self):
        self.scope()
        self.review("approved", "pool-b", "engine-b")
        old, base, head = self.merge_update(False, evil=True)
        self.record("resolution", head, "--merge-from", f"{self.base}..{old}", base=base)
        self.suppress_remerge_diff()

        output = self.land(risk="low", rc=3)
        self.assertIn("does not match tree", output.splitlines()[-1])
        self.assertNotIn("advisory:", output)
        self.assertNotIn("merge-review-chain", self.ledger.read_text())

    def test_manual_resolution_can_chain_to_later_automatic_merge(self):
        old, base, first = self.start_chain()
        _, base, manual = self.merge_update(True, old_head=first, old_base=base)
        action = self.land(risk="low", rc=3).splitlines()[-1]
        self.assertIn(f"{manual} --; record with", action)
        self.record("approved-resolution", manual, "--merge-from", f"{self.base}..{old}", base=base)
        self.record("original-rereview", old)
        _, _, automatic = self.merge_update(False, old_head=manual, old_base=base, scope=False)
        self.assertIn(f"advisory: chained merge {automatic}", self.land())
        self.record("late", first, "--finding-class", "security", base=self.git("rev-parse", f"{first}^2"),
                    result="findings")
        self.assertIn("late", self.land(risk="low", rc=3))

    def test_merge_plus_later_commit_prints_one_full_review(self):
        self.scope()
        self.review("approved", "pool-b", "engine-b")
        old, base, merge = self.merge_update(False, scope=False)
        (self.checkout / "index.txt").write_text("after the merge\n")
        self.git("commit", "-qam", "after merge")
        later = self.git("rev-parse", "HEAD")
        self.range = ["--base", base, "--head", later]
        action = self.land(risk="low", rc=3).splitlines()[-1]
        self.assertNotIn(f"--head {merge}", action)
        self.assertIn(f"--head {later}", action)
        self.assertNotIn("--merge-from", action)
        self.record("full-review", later, base=base)
        self.cli("scope", "--repo", str(self.checkout), "--base", base, "--ref", self.ref,
                 "--author", "pool-a:engine-a@high", "--author-role", "orchestrator")
        self.assertIn("action: land now", self.land(risk="low"))

    def test_findings_then_merge_then_fix_uses_two_reviews(self):
        self.scope()
        old = self.head
        self.record("finding", old, "--finding-class", "security", result="findings")
        _, base, merge = self.merge_update(True)
        fixed = self.advance("fix after merging")
        self.range = ["--base", base, "--head", fixed]
        held = self.land(risk="low", rc=3)
        self.assertIn(f"--head {fixed}", held)
        self.assertNotIn(f"--head {merge}", held)
        self.record("resolution", merge, "--merge-from", f"{self.base}..{old}", base=base)
        self.assertIn("--resolves finding", self.land(risk="low", rc=3))
        self.record("incomplete", fixed, "--delta-from", merge, base=base)
        self.assertIn("--resolves finding", self.land(risk="low", rc=3))
        self.record("fix", fixed, "--delta-from", merge, "--resolves", "finding", base=base)
        self.cli("scope", "--repo", str(self.checkout), "--base", base, "--ref", self.ref,
                 "--author", "pool-a:engine-a@high", "--author-role", "orchestrator")
        self.assertIn("action: land now", self.land(risk="low"))

        extra = self.advance("unreviewed after the fix")
        self.range = ["--base", base, "--head", extra]
        self.assertIn("hold landing", self.land(risk="low", rc=3))

    def test_rebase_preserves_a_fix_after_a_reviewed_merge(self):
        self.scope()
        old = self.head
        self.record("finding", old, "--finding-class", "security", result="findings")
        _, base, merge = self.merge_update(True)
        self.record("resolution", merge, "--merge-from", f"{self.base}..{old}", base=base)
        previous = self.base
        self.base = base
        fixed = self.advance("Fix after the merge")
        self.record("fix", fixed, "--delta-from", merge, "--resolves", "finding")
        self.assertIn("action: land now", self.land())

        # Retarget without dropping the reviewed merge resolution.
        self.base = previous
        self.git("commit", "--amend", "-qm", "Reword the fix")
        updated = self.git("rev-parse", "HEAD")
        self.range = ["--base", previous, "--head", updated]
        self.scope()
        # Retargeting also exposes the upstream commit outside the old range.
        out = self.record("rebased", updated, "--rebase-from", f"{base}..{fixed}", rc=1)
        self.assertIn("unmatched new commits", out)
        self.record("full-retarget", updated)
        self.assertIn("full current merge base", self.land(rc=3))
        self.git("update-ref", "refs/remotes/origin/main", previous)
        self.assertIn("action: land now", self.land())

    def test_findings_then_merge_then_fix_with_automatic_chaining_disabled(self):
        self.configure_target('- Repo-name: example\n- Review-options: {"chain_automatic_merges": false}\n')
        self.scope()
        old = self.head
        self.record("finding", old, "--finding-class", "security", result="findings")
        _, base, merge = self.merge_update(True, scope=False)
        fixed = self.advance("Fix after merging")
        self.range = ["--base", base, "--head", fixed]

        self.assertIn("orch.py review-round", self.land(risk="low", rc=3))
        self.git("checkout", "-q", "--detach", merge)
        self.cli("scope", "--repo", str(self.checkout), "--base", base, "--ref", self.ref,
                 "--author", "pool-b:engine-b@high", "--author-role", "implementer")
        self.cli("review-round", "--repo-dir", str(self.checkout), "--ref", self.ref,
                 "--base", base, "--head", merge, "--merge-from", f"{self.base}..{old}",
                 "--run-id", "resolution", "--result", "clean", "--evidence", "checks:green",
                 "--implementer", "engine-b", "--reviewer", "pool-a:engine-a@high")
        self.git("checkout", "-q", "--detach", fixed)
        missing = self.land(risk="low", rc=3)
        self.assertIn(f"--head {fixed} --delta-from {merge}", missing)
        self.assertIn("--resolves finding", missing)

        self.git("checkout", "-q", "--detach", base)
        rewritten = self.advance("Fix without incorporating the reviewed merge")
        wrong = self.record("wrong-fix", rewritten, "--delta-from", merge, "--resolves", "finding", base=base, rc=1)
        self.assertIn("orch.py review-round", wrong)
        self.assertIn(f"--base {base} --head {rewritten}", wrong)

        self.git("checkout", "-q", "--detach", merge)
        side = self.advance("Fix on another branch")
        self.record("side-fix", side, "--delta-from", merge, "--resolves", "finding", base=base)
        self.git("checkout", "-q", "--detach", fixed)
        self.range = ["--base", base, "--head", fixed]
        self.assertIn(f"--head {fixed} --delta-from {merge}", self.land(risk="low", rc=3))

        self.record("fix", fixed, "--delta-from", merge, "--resolves", "finding", base=base)
        self.cli("scope", "--repo", str(self.checkout), "--base", base, "--ref", self.ref,
                 "--author", "pool-a:engine-a@high", "--author-role", "orchestrator")
        self.assertIn("action: land now", self.land())
        rows = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        stale = [{**row, "old_head": "1" * 40} if row.get("run_id") == "resolution" else row for row in rows]
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in stale))
        self.assertIn("orch.py review-round", self.land(rc=3))
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rows if row.get("run_id") != "resolution"))
        self.assertIn("orch.py review-round", self.land(rc=3))

    def test_findings_then_fix_then_merge_uses_two_reviews(self):
        self.scope()
        old = self.head
        self.record("finding", old, "--finding-class", "security", result="findings")
        fixed = self.advance("fix before merging")
        _, base, merge = self.merge_update(True, old_head=fixed)
        held = self.land(risk="low", rc=3)
        self.assertIn(f"--head {merge}", held)
        self.assertNotIn(f"--head {fixed}", held)
        refused = self.record("early-resolution", merge, "--merge-from", f"{self.base}..{old}", base=base, rc=1)
        self.assertIn(f"{self.base}..{fixed}", refused)
        self.record("fix", fixed, "--delta-from", old, "--resolves", "finding")
        self.record("resolution", merge, "--merge-from", f"{self.base}..{old}", base=base)
        self.assertIn("action: land now", self.land(risk="low"))

    def test_fix_before_merge_cannot_skip_an_intermediate_finding(self):
        self.scope()
        original = self.head
        self.record("approved", original)
        intermediate = self.advance("add a feature")
        self.record("finding", intermediate, "--finding-class", "security", result="findings")
        fixed = self.advance("fix before merging")
        _, base, merge = self.merge_update(True, old_head=fixed)
        hold = self.land(risk="low", rc=3)
        self.assertIn(f"--head {merge}", hold)
        self.assertNotIn(f"--head {fixed}", hold)

        self.record("incomplete", fixed, "--delta-from", original)
        rejected = self.record("resolution", merge, "--merge-from", f"{self.base}..{fixed}", base=base, rc=1)
        self.assertIn("--resolves finding", rejected)
        self.record("fix", fixed, "--delta-from", original, "--resolves", "finding")
        self.record("resolution", merge, "--merge-from", f"{self.base}..{fixed}", base=base)
        self.assertIn("action: land now", self.land(risk="low"))

    def test_rebase_that_drops_a_reviewed_resolution_still_needs_full_review(self):
        self.scope()
        self.review("approved", "pool-b", "engine-b")
        old, base, resolved = self.merge_update(False, evil=True)
        self.record("merge-review", resolved, "--merge-from", f"{self.base}..{old}", base=base)
        self.git("checkout", "-q", "--detach", base)
        self.git("commit", "--allow-empty", "-qm", "further upstream update")
        latest = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/remotes/origin/main", latest)
        self.git("cherry-pick", old)
        rebased = self.git("rev-parse", "HEAD")
        summary = self.git("range-diff", "--no-patch", f"{base}..{resolved}", f"{latest}..{rebased}")
        self.assertRegex(summary, r"^1: +[0-9a-f]+ = +1:")
        self.assertFalse((self.checkout / "review-check.txt").exists())
        self.range = ["--base", latest, "--head", rebased]
        action = self.land(risk="low", rc=3).splitlines()[-1]
        self.assertIn(f"review the full range {latest}..{rebased}", action)
        self.assertIn(f"--head {rebased}", action)
        self.assertNotIn("--rebase-from", action)

        # Losing the merge's scope receipt cannot let the unchanged linear patch bypass the hold.
        rows = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        rows = [row for row in rows if not (row["event"] == "implementation" and row.get("head") == resolved)]
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rows))
        self.assertIn(f"review the full range {latest}..{rebased}", self.land(risk="low", rc=3))

    def test_rebase_cannot_reuse_resolution_through_a_delta_record(self):
        self.scope()
        self.review("approved", "pool-b", "engine-b")
        old, base, resolved = self.merge_update(False, evil=True)
        self.record("merge-review", resolved, "--merge-from", f"{self.base}..{old}", base=base)
        self.git("checkout", "-q", "--detach", base)
        self.git("cherry-pick", old)
        rebased = self.git("rev-parse", "HEAD")
        self.record("partial-rebase-review", rebased, "--delta-from", resolved, base=base)
        self.range = ["--base", base, "--head", rebased]
        self.assertIn(f"review the full range {base}..{rebased}", self.land(risk="low", rc=3))
        self.record("full-review", rebased, base=base)
        self.cli("scope", "--repo", str(self.checkout), "--base", base, "--ref", self.ref,
                 "--author", "pool-a:engine-a@high", "--author-role", "orchestrator")
        self.assertIn("action: land now", self.land(risk="low"))

    def test_historical_merge_with_a_newer_declared_base_rejects_the_review(self):
        original, merged_base, merged = self.start_chain()
        self.git("checkout", "-q", "--detach", merged_base)
        self.git("commit", "--allow-empty", "-qm", "Newer declared base")
        declared = self.git("rev-parse", "HEAD")
        self.git("commit", "--allow-empty", "-qm", "Current target")
        target = self.git("rev-parse", "HEAD")
        self.git("cherry-pick", original)
        updated = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/remotes/origin/main", target)
        out = self.record("rebased", updated, "--rebase-from", f"{declared}..{merged}", base=target, rc=1)
        self.assertIn(f"{declared} is not an ancestor of {merged}; review the full range", out)
        self.assertIn(f"--base {target} --head {updated}", out)
        self.assertIn("orch.py review-round", out)
        for suggestion in (" land-check", " push", " merge --", "resolve all findings"):
            self.assertNotIn(suggestion, out)

    def test_shallow_historical_merge_explains_missing_history(self):
        original, base, merged = self.start_chain()
        self.git("branch", "old", merged)
        self.git("checkout", "-q", "--detach", base)
        self.git("commit", "--allow-empty", "-qm", "New target")
        target = self.git("rev-parse", "HEAD")
        self.git("cherry-pick", original)
        updated = self.git("rev-parse", "HEAD")
        self.git("branch", "current", updated)
        shallow = self.root / "shallow"
        self.git("clone", "-q", "--depth=2", "--no-single-branch", "--branch", "current",
                 self.checkout.as_uri(), str(shallow))
        self.checkout = shallow
        (shallow / ".agents").mkdir(exist_ok=True)
        shutil.copy(self.policy, shallow / ".agents/orchestration.md")
        self.git("update-ref", "refs/remotes/origin/main", target)
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        self.assertEqual(self.git("rev-parse", "--is-shallow-repository"), "true")
        out = self.record("rebased", updated, "--rebase-from", f"{base}..{merged}", base=target, rc=1)
        self.assertIn("fetch --unshallow", out)
        self.assertNotIn("resolve all findings", out)
        self.assertNotIn("land-check", out)

    def test_shallow_checkout_holds_with_unshallow_command(self):
        _, _, head = self.start_chain()
        self.git("branch", "fixture-head", head)
        shallow = self.root / "shallow"
        self.git("clone", "-q", "--depth=2", "--branch", "fixture-head", self.checkout.as_uri(), str(shallow))
        self.checkout = shallow
        self.git("update-ref", "refs/remotes/origin/main", self.range[1])
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        self.assertEqual(self.git("rev-parse", "--is-shallow-repository"), "true")
        out = self.land(risk="low", rc=3)
        self.assertIn("in a shallow checkout", out)
        self.assertIn("fetch --unshallow", out)

    def test_missing_reviewed_commit_holds_with_fetch_command(self):
        old, _, _ = self.start_chain()
        (self.checkout / ".git" / "objects" / old[:2] / old[2:]).unlink()
        action = self.land(risk="low", rc=3).splitlines()[-1]
        self.assertIn(old, action)
        self.assertIn("fetch --all", action)

    def test_blocking_findings_on_automatic_intermediate_head_hold(self):
        _, base, first = self.start_chain()
        self.record("intermediate", first, "--finding-class", "security", base=base, result="findings")
        self.merge_update(False, old_head=first, old_base=base, scope=False)
        self.assertIn("intermediate", self.land(risk="low", rc=3))
        self.assertNotIn("merge-review-chain", self.ledger.read_text())

    def test_merge_with_second_parent_outside_declared_base_holds(self):
        _, _, merge = self.start_chain()
        self.range = ["--base", self.base, "--head", merge]
        action = self.land(risk="low", rc=3).splitlines()[-1]
        self.assertIn(f"cannot chain merge {merge}", action)
        self.assertIn(f"not reachable from {self.base}", action)

    def test_rewound_base_cannot_turn_upstream_code_into_reviewed_code(self):
        earlier_base = self.base
        self.git("checkout", "-q", "--detach", earlier_base)
        (self.checkout / "upstream.txt").write_text("upstream-only change\n")
        self.git("add", "upstream.txt")
        self.git("commit", "-qm", "new upstream base")
        self.base = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/remotes/origin/main", self.base)
        self.git("cherry-pick", self.head)
        self.head = self.git("rev-parse", "HEAD")
        self.range = ["--base", self.base, "--head", self.head]
        self.scope()
        self.review("approved", "pool-b", "engine-b")
        tree = self.git("rev-parse", "HEAD^{tree}")
        merge = self.git("commit-tree", tree, "-p", self.head, "-p", earlier_base, "-m", "merge rewound base")
        self.assertFalse(self.git("show", "--remerge-diff", "--format=", merge))
        self.range = ["--base", earlier_base, "--head", merge]
        self.assertIn(f"its base {self.base} is not reachable from {earlier_base}", self.land(risk="low", rc=3))

    def test_merge_with_reviewed_head_as_second_parent_holds(self):
        old, base, _ = self.start_chain()
        self.git("checkout", "-q", "--detach", base)
        self.git("merge", "--no-ff", "-qm", "merge with reversed parents", old)
        merge = self.git("rev-parse", "HEAD")
        self.range = ["--base", base, "--head", merge]
        action = self.land(risk="low", rc=3).splitlines()[-1]
        self.assertIn("cannot chain merge history", action)
        self.assertIn(old, action)
        output = self.record("invalid-topology", merge, "--merge-from", f"{self.base}..{old}", base=base, rc=1)
        actions = [line for line in output.splitlines() if line.startswith("action:")]
        self.assertEqual(len(actions), 1, output)
        prefix, separator, command = actions[0].partition(" and record it with: ")
        self.assertEqual(prefix, f"action: review the full range {base}..{merge}")
        self.assertTrue(separator)
        report = self.root / "full report.txt"
        report.write_text("VERDICT: clean\n")
        values = {"$REVIEW_REPORT_FILE": str(report), "$REVIEW_RUN_ID": "full-recovery",
                  "$REVIEWER": "pool-b:engine-b@high", "$IMPLEMENTER": "engine-a",
                  "$REVIEW_EVIDENCE": "checks:green"}
        args = [values.get(arg, arg) for arg in shlex.split(command)[2:]]
        self.assertIn("action: review complete", self.cli("review-round", *args))
        self.cli("scope", "--repo", str(self.checkout), "--base", base, "--ref", self.ref,
                 "--author", "pool-a:engine-a@high", "--author-role", "orchestrator")
        self.assertIn("action: land now", self.land(risk="low"))

    def test_opt_out_uses_previous_landing_behavior(self):
        self.configure_target('- Repo-name: example\n- Review-options: {"chain_automatic_merges": false}\n')
        _, base, first = self.start_chain()
        self.assertNotIn("advisory: chained merge", self.land(risk="low"))
        self.merge_update(False, old_head=first, old_base=base, scope=False)
        self.assertIn("equivalent patch", self.land(risk="low"))
        self.assertNotIn("merge-review-chain", self.ledger.read_text())

    def test_rebase_evidence_cannot_hide_unpaired_merge(self):
        old, base, head = self.merge_update(True)
        with self.assertRaisesRegex(ValueError, "merge"):
            orch_review_inputs.range_diff_pair(orch, str(self.checkout), (self.base, old), (base, head))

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
        self.git("update-ref", "refs/remotes/origin/main", self.base)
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
        self.git("update-ref", "refs/remotes/origin/main", base)
        self.git("checkout", "-q", "--detach", old)
        self.git("merge", "--no-ff", "-qm", "merge", base)
        head = self.git("rev-parse", "HEAD")
        self.range = ["--base", base, "--head", head]
        self.assertNotEqual(orch._review_patch_id(str(self.checkout), self.base, old),
                            orch._review_patch_id(str(self.checkout), base, head))
        self.cli("scope", "--repo", str(self.checkout), "--base", base, "--ref", self.ref,
                 "--author", "pool-a:engine-a@high", "--author-role", "orchestrator")
        self.assertIn("action: land now", self.land(risk="low"))
        for run in ("merged", "again"):
            self.assertIn("round: 1/12", self.record(run, head, base=base))

    def test_late_predecessor_finding_survives_merge_resolution_review(self):
        self.scope()
        self.review("approved", "pool-b", "engine-b")
        old, base, head = self.merge_update(True)
        self.record("merge-review", head, "--merge-from", f"{self.base}..{old}", base=base)
        self.record("late", old, "--finding-class", "security", result="findings")
        self.assertIn("late", self.land(risk="low", rc=3))

    def test_merge_resolution_review_does_not_cover_trailing_commit(self):
        self.scope()
        self.review("approved", "pool-b", "engine-b")
        old, base, merge = self.merge_update(True)
        later = self.advance("unreviewed trailing commit")
        self.range = ["--base", base, "--head", later]
        before = self.ledger.read_text()
        out = self.record("resolution", later, "--merge-from", f"{self.base}..{old}", base=base, rc=1)
        self.assertEqual(before, self.ledger.read_text())
        self.assertIn(f"--head {later}", out)
        self.assertNotIn(f"--head {merge}", out)
        self.assertIn(f"--head {later}", self.land(risk="low", rc=3))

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
        self.git("update-ref", "refs/remotes/origin/main", self.base)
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
        self.git("update-ref", "refs/remotes/origin/main", base)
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
        _, _, head = self.merge_update(False)
        fakebin = self.root / "fakebin"
        fakebin.mkdir()
        executable = fakebin / "git"
        executable.write_text(
            '#!/bin/sh\n'
            'if [ "$1" = "--version" ]; then echo "git version 2.37.8"; exit 0; fi\n'
            'case " $* " in *" --write-tree "*) echo "unknown option" >&2; exit 129;; esac\n'
            f'exec {shlex.quote(shutil.which("git"))} "$@"\n', encoding="utf-8")
        executable.chmod(0o755)
        self.env["PATH"] = str(fakebin) + os.pathsep + self.env["PATH"]
        action = self.land(risk="low", rc=3)
        self.assertIn(head, action)
        self.assertIn("git version 2.37.8", action)
        self.assertIn("Git 2.38", action)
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
            orch._review_deltas._landing_delta_reviews(orch, rows, delta, orch._review_options({}, {}), {})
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
