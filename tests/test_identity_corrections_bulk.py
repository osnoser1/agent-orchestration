"""Bulk identity correction (--bulk --expect): cohort safety, drift, aliases, split storage, and crash recovery."""

import json
import re
import shlex
import unittest
from pathlib import Path
from unittest.mock import patch

from tests._isolation import isolate_module, run_orch
from tests._orch_test_support import ORCH, orch
from tests.test_land_receipts import ReceiptFixture

setUpModule = isolate_module
refs = orch._refs
correction = orch._sibling_module("orch_identity_corrections")
reader = orch._sibling_module("orch_selection_history")
store_mod = orch._sibling_module("orch_store")
GITLAB = "gitlab.example/g/r"
MR_URL = f"https://{GITLAB}/-/merge_requests/7"
ISSUE_URL = f"https://{GITLAB}/-/issues/7"
SHORTHAND = GITLAB + "#7"


def _set_digest(output):
    match = re.search(r"^set-digest:\s+([0-9a-f]{64})$", output, re.M)
    if not match:
        raise AssertionError(f"missing set-digest in output:\n{output}")
    return match[1]


def _second_argv(output):
    action = output.strip().splitlines()[-1]
    _, sep, cmd = action.partition("; orch.py ")
    if not sep:
        raise AssertionError(f"missing exact second argv in action line:\n{action}")
    return shlex.split(cmd)


class BulkIdentityCorrections(ReceiptFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.git("remote", "set-url", "origin", f"https://{GITLAB}.git")
        self.ref = SHORTHAND

    def rows(self, ledger=None):
        path = str(ledger or self.ledger)
        return [(i, row) for i, row in orch._ledger.backend(path).iter_decisions() if row["event"] != "gate"]

    def run_cmd(self, command, *args, rc=0, ledger=None, assets=None):
        argv = [command, "--repo-dir", str(self.checkout), "--ledger", str(ledger or self.ledger), *args]
        if assets is not None:
            argv.extend(["--assets", str(assets)])
        if command != "correct-identity":
            argv.extend(["--catalog", str(self.catalog)])
        status, output = run_orch(orch, ORCH, argv, self.root, self.env)
        self.assertEqual(status, rc, output)
        return output

    def correct(self, *args, rc=0, ledger=None, assets=None):
        return self.run_cmd("correct-identity", *args, rc=rc, ledger=ledger, assets=assets)

    def _proven_row(self, ref, run_id="r1", *, repo="example", remote=GITLAB, item="7", extra=None):
        host, path = remote.split("/", 1)
        fact = dict(version=1, authority=host, repo_path=path, kind="unknown", item_id=item, proof={"fetch": remote})
        row = dict(event="review-round", role="reviewer", repo=repo, run_id=run_id,
                   result="findings", ref=ref, ref_identity=fact)
        if extra:
            row.update(extra)
        return row

    def test_flag_validation_and_mutual_exclusion(self):
        row = self._proven_row("https:-gitlab.example-g-r---merge_requests-7")
        self.ledger.write_text(json.dumps(row) + "\n", encoding="utf-8")
        d = correction.digest(row)
        before = self.ledger.read_bytes()
        for bad_args in (
            ("--digest", d, "--bulk", "--ref", MR_URL, "--dry-run"),
            ("--digest", d, "--expect", "0" * 64, "--ref", MR_URL, "--dry-run"),
            ("--digest", d, "--bulk", "--expect", "0" * 64, "--ref", MR_URL),
            ("--expect", "0" * 64, "--ref", MR_URL, "--dry-run"),
            ("--bulk", "--dry-run"),
            ("--bulk", "--ref", MR_URL),
            ("--bulk", "--ref", MR_URL, "--expect", ""),
            ("--bulk", "--ref", SHORTHAND, "--dry-run"),
            ("--bulk", "--ref", "PR-7", "--dry-run"),
            ("--bulk", "--ref", f"https://{GITLAB}/-/merge_requests/EX-7", "--dry-run"),
        ):
            with self.subTest(args=bad_args):
                out = self.correct(*bad_args, rc=1)
                self.assertIn("action:", out.splitlines()[-1])
        self.assertEqual(self.ledger.read_bytes(), before)

    def test_preview_second_argv_friction_budget_and_sanitization(self):
        rows = [
            self._proven_row("https:-gitlab.example-g-r---merge_requests-7", run_id="r1"),
            self._proven_row("https:-gitlab.example-g-r---merge_requests-7", run_id="r2"),
            dict(event="review-round", role="reviewer", repo="example", run_id="unv1", result="findings", ref="PR-7"),
            self._proven_row("https:-gitlab.example-g-r---merge_requests-8", run_id="other-item", item="8"),
            self._proven_row("https:-gitlab.example-g-r---merge_requests-7", run_id="other-proj", repo="frontend"),
        ]
        self.ledger.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        before = self.ledger.read_bytes()
        dirty_url = f"https://user:secret@{GITLAB}/-/merge_requests/7?private_token=tok#note_1"
        preview = self.correct("--ref", dirty_url, "--bulk", "--dry-run")
        self.assertEqual(self.ledger.read_bytes(), before)
        self.assertNotIn("secret", preview)
        self.assertNotIn("private_token", preview)
        self.assertNotIn("note_1", preview)
        self.assertIn("included=2 (missing=2, already_bound=0), skipped=1", preview)
        self.assertIn("missing original repository proof", preview)
        self.assertNotIn("other-item", preview)
        self.assertNotIn("other-proj", preview)
        digest = _set_digest(preview)
        second = _second_argv(preview)
        self.assertEqual(second[0], "correct-identity")
        self.assertIn("--bulk", second)
        self.assertIn("--expect", second)
        self.assertEqual(second[second.index("--expect") + 1], digest)
        self.assertEqual(second[second.index("--ref") + 1], MR_URL)
        self.assertNotIn("--dry-run", second)
        status, write_out = run_orch(orch, ORCH, second, self.root, self.env)
        self.assertEqual(status, 0, write_out)
        self.assertEqual(len(self.rows()), len(rows) + 2)
        after_write = self.ledger.read_bytes()
        status, replay_out = run_orch(orch, ORCH, second, self.root, self.env)
        self.assertEqual(status, 0, replay_out)
        self.assertEqual(self.ledger.read_bytes(), after_write)
        resolved = correction.load_bindings(orch, str(self.ledger))
        self.assertEqual(resolved[correction.digest(rows[0])], ("pr", GITLAB, "7"))
        self.assertEqual(resolved[correction.digest(rows[1])], ("pr", GITLAB, "7"))
        self.assertNotIn(correction.digest(rows[2]), resolved)
        self.assertNotIn(correction.digest(rows[3]), resolved)
        self.assertNotIn(correction.digest(rows[4]), resolved)

    def test_shorthand_only_cohort_refused_without_independent_evidence(self):
        self.run_cmd("scope", "--author", "pool-a:engine-a@high", "--author-role", "orchestrator",
                     "--base", self.base, "--head", self.head, "--ref", SHORTHAND)
        self.record("r1", self.head, result="findings")
        h2 = self.advance("fix one")
        self.record("r2", h2, result="findings")
        before = self.ledger.read_bytes()
        out = self.correct("--ref", MR_URL, "--bulk", "--dry-run", rc=1)
        self.assertIn("shorthand-only", out.lower())
        self.assertIn("action:", out.splitlines()[-1])
        self.assertEqual(self.ledger.read_bytes(), before)
        uncertain_rows = [row for _, row in self.rows() if correction.uncertain(orch, row)]
        self.assertGreaterEqual(len(uncertain_rows), 3)
        self.correct("--digest", correction.digest(uncertain_rows[0]), "--ref", MR_URL)
        preview = self.correct("--ref", MR_URL, "--bulk", "--dry-run")
        self.assertIn(f"included={len(uncertain_rows)} (missing={len(uncertain_rows) - 1}, already_bound=1), skipped=0",
                      preview)
        status, write_out = run_orch(orch, ORCH, _second_argv(preview), self.root, self.env)
        self.assertEqual(status, 0, write_out)
        resolved = correction.load_bindings(orch, str(self.ledger))
        for _, row in self.rows():
            if correction.uncertain(orch, row):
                self.assertEqual(resolved.get(correction.digest(row)), ("pr", GITLAB, "7"))

    def test_untraced_shorthand_not_swept_by_number(self):
        self.run_cmd("scope", "--author", "pool-a:engine-a@high", "--author-role", "orchestrator",
                     "--base", self.base, "--head", self.head, "--ref", MR_URL)
        self.record("r1", self.head, result="findings")
        untraced = self._proven_row(SHORTHAND, run_id="orphan-run")
        with self.ledger.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(untraced) + "\n")
        preview = self.correct("--ref", MR_URL, "--bulk", "--dry-run")
        self.assertIn("included=1 (missing=1, already_bound=0), skipped=1", preview)
        self.assertIn("orphan-run", preview)
        self.assertNotIn(f"included: {correction.digest(untraced)}", preview)
        self.assertIn("skipped: review-round - orphan-run", preview)
        status, out = run_orch(orch, ORCH, _second_argv(preview), self.root, self.env)
        self.assertEqual(status, 0, out)
        resolved = correction.load_bindings(orch, str(self.ledger))
        self.assertNotIn(correction.digest(untraced), resolved)

    def test_contradictory_and_opposing_members_rejected_before_append(self):
        good = self._proven_row("https:-gitlab.example-g-r---merge_requests-7", run_id="r1")
        cases = [
            ("opposing_flat_proven", self._proven_row("https:-gitlab.example-g-r---issues-7", run_id="r2")),
            ("opposing_unverified_url", dict(event="review-round", repo="example", run_id="r2", ref=ISSUE_URL)),
            ("opposing_unverified_flat", dict(event="review-round", repo="example", run_id="r2",
                                              ref="https:-gitlab.example-g-r---issues-7")),
            ("malformed_fact", dict(event="review-round", repo="example", run_id="r2", ref=SHORTHAND,
                                    ref_identity={"version": 1, "kind": "unknown", "authority": "gitlab.example",
                                                  "repo_path": "g/r", "item_id": "7", "proof": {"bad": True}})),
            ("contradictory_mixed_route", self._proven_row(
                "https:-gitlab.example-g-r---merge_requests-7-issues-7", run_id="r2")),
            ("unverified_mixed_route", dict(event="review-round", repo="example", run_id="r2",
                                            ref="https:-gitlab.example-g-r---merge_requests-7-issues-7")),
        ]
        for name, bad in cases:
            with self.subTest(case=name):
                self.ledger.write_text(json.dumps(good) + "\n" + json.dumps(bad) + "\n", encoding="utf-8")
                before = self.ledger.read_bytes()
                out = self.correct("--ref", MR_URL, "--bulk", "--dry-run", rc=1)
                self.assertIn("action:", out.splitlines()[-1])
                self.assertEqual(self.ledger.read_bytes(), before)

    def test_lock_drift_and_alias_drift_rejected(self):
        row1 = self._proven_row("https:-gitlab.example-g-r---merge_requests-7", run_id="r1")
        row2 = self._proven_row("https:-gitlab.example-g-r---merge_requests-7", run_id="r2")
        self.ledger.write_text(json.dumps(row1) + "\n", encoding="utf-8")
        preview = self.correct("--ref", MR_URL, "--bulk", "--dry-run")
        digest = _set_digest(preview)
        orig_iter = store_mod.JsonlStore.iter_decisions
        calls = [0]

        def concurrent_append(store, *args, **kwargs):
            items = list(orig_iter(store, *args, **kwargs))
            calls[0] += 1
            if calls[0] == 2:
                with open(store.path, "a", encoding="utf-8") as stream:
                    stream.write(json.dumps(row2) + "\n")
            return iter(items)

        with patch.object(store_mod.JsonlStore, "iter_decisions", concurrent_append):
            out = self.correct("--ref", MR_URL, "--bulk", "--expect", digest, rc=1)
        self.assertIn("drift", out.lower())
        self.assertEqual(len(self.rows()), 2)

        alias_assets = self.root / "alias.yaml"
        alias_assets.write_text("preferences:\n  ledger:\n    repo_aliases:\n      legacy-ex: example\n",
                                encoding="utf-8")
        aliased = self._proven_row("https:-gitlab.example-g-r---merge_requests-7", run_id="r3", repo="legacy-ex")
        self.ledger.write_text(json.dumps(aliased) + "\n", encoding="utf-8")
        p1 = self.correct("--ref", MR_URL, "--bulk", "--dry-run", assets=alias_assets)
        d1 = _set_digest(p1)
        alias_assets.write_text("preferences:\n  ledger:\n    repo_aliases:\n      legacy-ex: example\n      other: example\n",
                                encoding="utf-8")
        out = self.correct("--ref", MR_URL, "--bulk", "--expect", d1, assets=alias_assets, rc=1)
        self.assertIn("drift", out.lower())
        self.assertEqual(len(self.rows()), 1)

    def test_split_storage_partial_io_and_corrupt_cache_recovery(self):
        split_assets = self.root / "split.yaml"
        split_assets.write_text("preferences:\n  ledger:\n    layout: split\n", encoding="utf-8")
        split_ledger = self.root / "split.jsonl"
        self.run_cmd("scope", "--assets", str(split_assets), "--author", "pool-a:engine-a@high",
                     "--author-role", "orchestrator", "--base", self.base, "--head", self.head, "--ref", MR_URL,
                     ledger=split_ledger)
        self.run_cmd("review-round", "--assets", str(split_assets), "--ref", SHORTHAND, "--run-id", "sp1",
                     "--base", self.base, "--head", self.head, "--reviewer", "pool-b:engine-b@high",
                     "--implementer", "engine-a", "--evidence", "checks:green", "--result", "findings",
                     ledger=split_ledger)
        h2 = self.advance("split fix")
        self.run_cmd("review-round", "--assets", str(split_assets), "--ref", SHORTHAND, "--run-id", "sp2",
                     "--base", self.base, "--head", h2, "--reviewer", "pool-b:engine-b@high",
                     "--implementer", "engine-a", "--evidence", "checks:green", "--result", "findings",
                     ledger=split_ledger)
        preview = self.correct("--ref", MR_URL, "--bulk", "--dry-run", ledger=split_ledger, assets=split_assets)
        digest = _set_digest(preview)
        uncertain_rows = [row for _, row in self.rows(split_ledger) if correction.uncertain(orch, row)]
        self.assertEqual(len(uncertain_rows), 2)
        orig_write = store_mod.JsonlStore._write

        def partial_write(store, target, rows, mode, limit, paired):
            orig_write(store, target, rows[:1], mode, limit, paired)
            raise OSError("disk full")

        with patch.object(store_mod.JsonlStore, "_write", partial_write):
            out = self.correct("--ref", MR_URL, "--bulk", "--expect", digest,
                               ledger=split_ledger, assets=split_assets, rc=1)
        self.assertIn("restore ledger access", out)
        Path(str(split_ledger) + ".identity-cache.json").write_text("{broken", encoding="utf-8")
        self.correct("--ref", MR_URL, "--bulk", "--expect", digest, ledger=split_ledger, assets=split_assets)
        after = split_ledger.read_bytes()
        self.correct("--ref", MR_URL, "--bulk", "--expect", digest, ledger=split_ledger, assets=split_assets)
        self.assertEqual(split_ledger.read_bytes(), after)
        resolved = correction.load_bindings(orch, str(split_ledger))
        mr_target = {"ref_identity": refs.resolve_ref(orch, MR_URL, "example", [GITLAB])}
        issue_target = {"ref_identity": refs.resolve_ref(orch, ISSUE_URL, "example", [GITLAB])}
        compact = [r for _, r in reader.ranking_rows(orch, str(split_ledger))]
        self.assertEqual(len(compact), 2)
        for row in compact:
            self.assertEqual(refs.classify_refs(orch, row, mr_target, corrections=resolved), "same")
            self.assertEqual(refs.classify_refs(orch, row, issue_target, corrections=resolved), "distinct")

    def test_route_drift_selection_linkage_and_unrelated_duplicate_ignored(self):
        self.run_cmd("scope", "--author", "pool-a:engine-a@high", "--author-role", "orchestrator",
                     "--base", self.base, "--head", self.head, "--ref", MR_URL)
        cap_row = self._proven_row(SHORTHAND, run_id="cap1", extra=dict(
            event="review-cap", base=self.base, head=self.head, cycle="cyc-1"))
        sel_row = self._proven_row(SHORTHAND, run_id="sel-1", extra=dict(
            event="select", worker_run="w-1", cycle="cyc-1"))
        rev_row = self._proven_row(SHORTHAND, run_id="w-1")
        unrelated_dup = self._proven_row(GITLAB + "#99", run_id="other99", item="99")
        with self.ledger.open("a", encoding="utf-8") as stream:
            for r in (cap_row, sel_row, rev_row, unrelated_dup, unrelated_dup):
                stream.write(json.dumps(r) + "\n")
        preview = self.correct("--ref", MR_URL, "--bulk", "--dry-run")
        digest = _set_digest(preview)
        self.assertIn("included=3 (missing=3, already_bound=0), skipped=0", preview)
        out = self.correct("--ref", MR_URL, "--bulk", "--dry-run", "--expect", "0" * 64, rc=1)
        self.assertIn("drift", out.lower())
        pull_url = f"https://{GITLAB}/pull/7"
        out = self.correct("--ref", pull_url, "--bulk", "--expect", digest, rc=1)
        self.assertIn("drift", out.lower())
        self.correct("--ref", MR_URL, "--bulk", "--expect", digest)
        resolved = correction.load_bindings(orch, str(self.ledger))
        for r in (cap_row, sel_row, rev_row):
            self.assertEqual(resolved.get(correction.digest(r)), ("pr", GITLAB, "7"))
        self.assertNotIn(correction.digest(unrelated_dup), resolved)

