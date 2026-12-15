"""Row-specific, append-only shadow corrections across both ledger projections."""

import json
import shlex
import unittest
from argparse import Namespace
from unittest.mock import patch

from tests._isolation import isolate_module
from tests._orch_test_support import orch
from tests.test_land_receipts import ReceiptFixture

setUpModule = isolate_module
refs = orch._refs
correction = orch._sibling_module("orch_identity_corrections")
reader = orch._sibling_module("orch_selection_history")
REMOTE = "github.com/team/example"
REF = REMOTE + "#7"


class Corrections(ReceiptFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.git("remote", "add", "origin", f"https://{REMOTE}.git")
        self.ref = "PR-7"
        self.target = {"ref_identity": refs.resolve_ref(orch, REF, "example", [REMOTE])}

    def rows(self):
        return [(i, row) for i, row in orch._ledger.backend(str(self.ledger)).iter_decisions() if row["event"] != "gate"]

    def correct(self, *args, rc=0):
        return self.cli("correct-identity", "--repo-dir", str(self.checkout), "--ledger", str(self.ledger), *args, rc=rc)

    def test_first_write_and_exact_retry(self):
        output = self.record("run0", self.head, "--full", "--finding-class", "security",
                             "--finding-class", "follow-up", result="findings")
        self.assertIn("round: 1/3", output)
        self.assertNotIn("restore ledger", output)
        retry = shlex.split(output.split("retry: ")[1].splitlines()[0])
        self.assertEqual(retry[retry.index("--ref") + 1], REF)
        self.assertEqual(retry.count("--finding-class"), 2)
        self.assertEqual(retry[retry.index("--run-id") + 1], "run0")
        self.assertEqual(len(self.rows()), 1)

    def test_no_shadow_read_of_pending_round(self):
        cap = orch._sibling_module("orch_review_cap")
        args = Namespace(cmd="review-round", ref=self.ref, ledger=str(self.ledger))
        record = {"ref": self.ref, "repo": "example", "event": "review-round", "run_id": "run0"}
        with refs.change_input(orch, args), patch.object(cap, "history", side_effect=AssertionError):
            self.assertEqual(cap.report_recorded_cap(orch, args, ".", "example", self.ref, str(self.ledger),
                                                     {}, 1, record, {}, ([], {}, {})), (1, False))

    def test_append_once_and_classify_warm_and_cold(self):
        self.record("run0", self.head, result="findings")
        row = self.rows()[0][1]
        old = self.ledger.read_bytes()
        digest = correction.digest(row)
        path = str(self.ledger)
        reader.ranking_rows(orch, path)
        command = self.correct("--dry-run")
        self.assertIn("--digest " + digest, command)
        self.assertIn(REF, command)
        args = ("--ref", REF, "--digest", digest)
        self.correct(*args, "--dry-run")
        self.assertEqual(old, self.ledger.read_bytes())
        self.correct(*args)
        self.correct(*args)
        self.assertTrue(self.ledger.read_bytes().startswith(old))
        self.assertEqual(len(self.rows()), 2)
        bindings = correction.load_bindings(orch, path)
        self.assertEqual(refs.classify_refs(orch, row, self.target, corrections=bindings), "same")
        for _ in range(2):
            compact = reader.ranking_rows(orch, path)[0][1]
            self.assertNotIn("idempotency_key", compact)
            self.assertEqual(correction.digest(compact), digest)
            self.assertEqual(refs.classify_refs(orch, compact, self.target, corrections=bindings), "same")
        self.ref = REF
        output = self.record("run1", self.head)
        self.assertIn("current=distinct shadow=same", output)
        self.assertNotIn("cap", [diff["reader"] for diff in self.rows()[-1][1]["ref_shadow"]])

    def test_duplicate_target_unproven_and_conflicting_bindings(self):
        row = {"event": "review-round", "repo": "example", "ref": "PR-7"}
        digest = correction.digest(row)
        event = dict(event=correction.EVENT, row_digest=digest, identity=self.target["ref_identity"])
        other = "github.com/other/example"
        conflict = dict(event, identity=refs.resolve_ref(orch, other + "#7", "example", [other]))
        for entries in ([event, row], [row, event, row], [row, event, conflict], [row, conflict, event],
                        [row, dict(event, identity={})], [row, dict(event, row_digest="0" * 64)]):
            bindings = correction.bindings(orch, list(enumerate(entries)))
            self.assertEqual(refs.classify_refs(orch, row, self.target, corrections=bindings), "unresolved")
        self.assertEqual(correction.digest(dict(row, _ledger_order=1)), digest)
        self.assertNotEqual(correction.digest(dict(row, note="different")), digest)
        self.assertNotEqual(correction.digest(dict(row, _source_digest=digest)), digest)

    def test_identical_summaries_do_not_share_a_binding(self):
        row = dict(event="review-round", role="reviewer", ref="PR-7", repo="example", run_id="same")
        raw = [dict(row, note="one"), dict(row, note="two")]
        self.ledger.write_text("".join(json.dumps(r) + "\n" for r in raw))
        self.correct("--ref", REF, "--digest", correction.digest(raw[0]))
        path = str(self.ledger)
        compact = [r for _, r in reader.ranking_rows(orch, path)]
        self.assertEqual(compact[0], compact[1])
        bindings = correction.load_bindings(orch, path)
        for projection in (raw, compact):
            self.assertEqual([refs.classify_refs(orch, r, self.target, corrections=bindings)
                              for r in projection], ["same", "unresolved"])
        with refs.change_input(orch, Namespace(cmd="land-check", ledger=path, ref=REF)):
            self.assertEqual(refs.comparison_target(orch, compact[0]), refs.comparison_target(orch, self.target))

    def test_unverified_friction_with_flattened_label_is_correctable(self):
        row = dict(event="friction", component="project", repo="example", ref="github.com-team-example#7",
                   ref_identity=dict(version=1, kind="unverified", claim=REMOTE, item_id="7"))
        self.ledger.write_text(json.dumps(row) + "\n")
        args = ("--digest", correction.digest(row))
        self.correct(*args, "--ref", REF)
        self.git("remote", "add", "other", "https://github.com/other/example.git")
        self.assertIn("conflicting correction", self.correct(*args, "--ref", "github.com/other/example#7", rc=1))
        self.assertEqual(len(self.rows()), 2)
        self.assertEqual(reader.ranking_rows(orch, str(self.ledger)), [])
        bindings = correction.load_bindings(orch, str(self.ledger))
        self.assertEqual(refs.classify_refs(orch, row, self.target, corrections=bindings), "same")

    def test_issue_retry_preserves_kind_without_echoing_url_credentials(self):
        row = dict(event="review-round", repo="example", ref="example#7",
                   ref_identity=dict(version=1, kind="unverified", claim="example", item_id="7", item_kind="issue"))
        self.ledger.write_text(json.dumps(row) + "\n")
        args = ("--digest", correction.digest(row))
        self.correct(*args, "--ref", REF, rc=1)
        output = self.correct(*args, "--ref", f"https://user:secret@{REMOTE}/issues/7?query=sensitive", "--dry-run")
        self.assertIn(f"https://{REMOTE}/issues/7", output)
        self.assertNotIn("secret", output)
        self.assertNotIn("sensitive", output)

    def test_reject_wrong_target_or_missing_proof_without_writing(self):
        self.record("run0", self.head)
        digest = correction.digest(self.rows()[0][1])
        old = self.ledger.read_bytes()
        for value in ("PR-7", "other/example#7", REMOTE + "#8"):
            self.correct("--ref", value, "--digest", digest, rc=1)
        self.correct("--ref", REF, "--digest", "0" * 64, rc=1)
        self.assertEqual(old, self.ledger.read_bytes())
        self.ledger.write_bytes(old + old)
        self.correct("--ref", REF, "--digest", digest, rc=1)
        self.assertEqual(old + old, self.ledger.read_bytes())
