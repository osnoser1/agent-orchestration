"""Unified correction vetoes, alias scoping, provenance, lock drift, split storage, and crash recovery."""

import json
import unittest
from argparse import Namespace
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
REMOTE = "github.com/team/example"
GITLAB = "gitlab.example/g/r"


def unverified(claim="", item="7", kind="unknown"):
    return dict(version=1, kind="unverified", item_kind=kind, item_id=item, claim=claim)


class CorrectionVetoes(ReceiptFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.git("remote", "set-url", "origin", f"https://{REMOTE}.git")
        self.ref = "PR-7"

    def rows(self, ledger=None):
        path = str(ledger or self.ledger)
        return [(i, row) for i, row in orch._ledger.backend(path).iter_decisions() if row["event"] != "gate"]

    def run_cmd(self, command, *args, rc=0, ledger=None):
        argv = [command, "--repo-dir", str(self.checkout), "--ledger", str(ledger or self.ledger), *args]
        if command != "correct-identity":
            argv.extend(["--catalog", str(self.catalog)])
        status, output = run_orch(orch, ORCH, argv, self.root, self.env)
        self.assertEqual(status, rc, output)
        return output

    def correct(self, *args, rc=0, ledger=None):
        return self.run_cmd("correct-identity", *args, rc=rc, ledger=ledger)

    def _proven_row(self, remote, ref, run_id="r1", repo="example"):
        host, path = remote.split("/", 1)
        fact = dict(version=1, authority=host, repo_path=path, kind="unknown", item_id="7", proof={"fetch": remote})
        return dict(event="review-round", role="reviewer", repo=repo, run_id=run_id,
                    result="findings", ref=ref, ref_identity=fact)

    def test_unknown_kind_does_not_bypass_route_veto(self):
        for remote, label_ref, row_kind, ok_route, bad_route in (
            (GITLAB, "https:-gitlab.example-g-r---merge_requests-7", "pr", "merge_requests", "issues"),
            ("gitlab.example/g/sub/r", "https:-gitlab.example-g-sub-r---merge_requests-7", "pr", "merge_requests", "issues"),
            ("gitlab.example/team/example-app", "https:-gitlab.example-team-example-app---issues-7", "issue", "issues", "merge_requests"),
        ):
            with self.subTest(remote=remote, route=ok_route):
                self.git("remote", "set-url", "origin", f"https://{remote}.git")
                row = self._proven_row(remote, label_ref)
                self.ledger.write_text(json.dumps(row) + "\n")
                d = correction.digest(row)
                ok_url = f"https://{remote}/-/{ok_route}/7"
                bad_url = f"https://{remote}/-/{bad_route}/7"
                ok_key = (row_kind, remote, "7")
                bad_key = ("issue" if row_kind == "pr" else "pr", remote, "7")
                self.assertTrue(correction.compatible(orch, row, ok_key, ("example", {})))
                self.assertFalse(correction.compatible(orch, row, bad_key, ("example", {})))
                shown = correction.shown_ref(orch, row)
                self.assertIn(f"({row_kind})", shown)
                self.assertIn(remote, shown)
                listing = self.correct("--dry-run")
                self.assertIn(f"--digest {d} --ref {ok_url}", listing)
                self.assertNotIn(bad_url, listing)
                old = self.ledger.read_bytes()
                self.correct("--digest", d, "--ref", bad_url, "--dry-run", rc=1)
                self.correct("--digest", d, "--ref", bad_url, rc=1)
                self.assertEqual(self.ledger.read_bytes(), old)
                forged = dict(event=correction.EVENT, repo="example", row_digest=d,
                              identity=refs.resolve_ref(orch, bad_url, "example", [remote]))
                self.assertIsNone(correction.bindings(orch, [(0, row), (1, forged)])[d])
                self.assertIn("binding valid", self.correct("--digest", d, "--ref", ok_url, "--dry-run"))
                self.assertIn("binding recorded", self.correct("--digest", d, "--ref", ok_url))
                self.assertIn("binding already recorded", self.correct("--digest", d, "--ref", ok_url))
                self.assertEqual(len(self.rows()), 2)
                self.assertEqual(correction.load_bindings(orch, str(self.ledger))[d], ok_key)
                other_label = dict(row, ref="https:-gitlab.example-other-r---" + ok_route + "-7")
                self.assertFalse(correction.compatible(orch, other_label, ok_key, ("example", {})))

    def test_contradictory_route_vetoes_on_shared_forge(self):
        pr_key, issue_key = ("pr", REMOTE, "8"), ("issue", REMOTE, "8")
        issue_url, pr_url = f"https://{REMOTE}/issues/8", f"https://{REMOTE}/pull/8"
        for ref, extra in (
            ("https:-github.com-team-example-issues-8", {}),
            ("https://github.com/team/example/issues/8", {"ref_identity": unverified(REMOTE, item="8")}),
            ("github.com/team/example/issues/8", {"ref_identity": unverified(REMOTE, item="8")}),
        ):
            row = dict(event="review-round", repo="example", run_id="r1", ref=ref, **extra)
            with self.subTest(issue_ref=ref):
                self.assertFalse(correction.compatible(orch, row, pr_key, ("example", {})))
                self.assertTrue(correction.compatible(orch, row, issue_key, ("example", {})))
                self.assertIn("(issue)", correction.shown_ref(orch, row))
                self.ledger.write_text(json.dumps(row) + "\n")
                listing = self.correct("--dry-run")
                self.assertIn(issue_url, listing)
                self.assertNotIn(f"--ref '{REMOTE}#8'", listing)
                self.assertNotIn(f"--ref {REMOTE}#8", listing)
                self.correct("--digest", correction.digest(row), "--ref", REMOTE + "#8", "--dry-run", rc=1)
                forged = dict(event=correction.EVENT, repo="example", row_digest=correction.digest(row),
                              identity=refs.resolve_ref(orch, REMOTE + "#8", "example", [REMOTE]))
                self.assertIsNone(correction.bindings(orch, [(0, row), (1, forged)])[correction.digest(row)])
                args = Namespace(cmd="review-round", ref=ref, repo_dir=str(self.checkout),
                                 _identity_argv=("review-round", "--ref", ref))
                self.assertNotIn(f"{REMOTE}#8", correction.retry(refs.Change(orch, args), "example"))
        app_remote = "github.com/team/example-app"
        app_row = dict(event="review-round", repo="example", run_id="r1",
                       ref="https:-github.com-team-example-app-issues-8",
                       ref_identity=unverified(app_remote, item="8"))
        self.assertFalse(correction.compatible(orch, app_row, ("pr", app_remote, "8"), ("example", {})))
        self.assertIn("(issue)", correction.shown_ref(orch, app_row))
        for ref, extra in (
            ("https:-github.com-team-example-pull-8", {}),
            ("github.com/team/example/pull/8", {"ref_identity": unverified(REMOTE, item="8")}),
            ("PR-8", {}),
        ):
            row = dict(event="review-round", repo="example", run_id="r1", ref=ref, **extra)
            with self.subTest(pr_ref=ref):
                self.assertFalse(correction.compatible(orch, row, issue_key, ("example", {})))
                self.assertTrue(correction.compatible(orch, row, pr_key, ("example", {})))
                self.ledger.write_text(json.dumps(row) + "\n")
                self.correct("--digest", correction.digest(row), "--ref", issue_url, "--dry-run", rc=1)
                self.assertIn("binding valid", self.correct("--digest", correction.digest(row), "--ref", pr_url, "--dry-run"))

    def test_mixed_ambiguous_flattened_and_nonnumeric_ids(self):
        self.git("remote", "set-url", "origin", f"https://{GITLAB}.git")
        mixed_row = self._proven_row(GITLAB, "https:-gitlab.example-g-r---issues-7-merge_requests-7")
        self.assertFalse(correction.compatible(orch, mixed_row, ("pr", GITLAB, "7"), ("example", {})))
        self.assertFalse(correction.compatible(orch, mixed_row, ("issue", GITLAB, "7"), ("example", {})))
        self.assertIn("conflicting route", correction.shown_ref(orch, mixed_row))
        self.ledger.write_text(json.dumps(mixed_row) + "\n")
        listing = self.correct("--dry-run")
        self.assertIn("skipped:", listing)
        self.assertNotIn("candidate:", listing)
        ambig = dict(event="review-round", repo="example", run_id="r1",
                     ref="https:-gitlab.example-g-sub-r---merge_requests-7")
        self.assertFalse(correction.compatible(orch, ambig, ("pr", "gitlab.example/g/sub/r", "7"), ("example", {})))
        bad_tail = dict(event="review-round", repo="example", run_id="r1",
                        ref="https:-github.com-team-example-pull-8-files-9")
        self.assertFalse(correction.compatible(orch, bad_tail, ("pr", REMOTE, "8"), ("example", {})))
        self.assertFalse(correction.compatible(orch, bad_tail, ("pr", REMOTE, "9"), ("example", {})))
        self.git("remote", "set-url", "origin", f"https://{REMOTE}.git")
        self.assertIsNone(correction.proven(orch, refs.resolve_ref(orch, REMOTE + "#EX-7", "example", [REMOTE])))
        for bad_ref, item in ((REMOTE + "#EX-7", "EX-7"), ("example#EX-7", "EX-7"), ("example#0", "0"),
                              ("example#07", "07"), ("https:-github.com-team-example-pull-requests-EX-7", "EX-7")):
            row = dict(event="review-round", repo="example", run_id="r1", ref=bad_ref,
                       ref_identity=unverified("" if item == "EX-7" else "example", item=item))
            with self.subTest(bad_ref=bad_ref):
                self.assertFalse(correction.compatible(orch, row, ("pr", REMOTE, item), ("example", {})))
                self.ledger.write_text(json.dumps(row) + "\n")
                out = self.correct("--dry-run")
                self.assertIn("unsupported nonnumeric item ID", out)
                self.assertNotIn("candidate:", out)
                err = self.correct("--digest", correction.digest(row), "--ref", REMOTE + "#7", "--dry-run", rc=1)
                self.assertIn("unsupported nonnumeric item ID", err)
                args = Namespace(cmd="review-round", ref=bad_ref, repo_dir=str(self.checkout),
                                 _identity_argv=("review-round", "--ref", bad_ref))
                self.assertIn("unsupported nonnumeric item ID", correction.retry(refs.Change(orch, args), "example"))

    def test_aliases_scope_identically_at_proposal_and_read(self):
        self.git("remote", "set-url", "origin", f"https://{GITLAB}.git")
        assets = self.root / "aliases.yaml"
        assets.write_text("preferences:\n  ledger:\n    repo_aliases:\n      frontend: example\n", encoding="utf-8")
        row = self._proven_row(GITLAB, GITLAB + "#7", repo="frontend")
        self.ledger.write_text(json.dumps(row) + "\n")
        d, mr = correction.digest(row), f"https://{GITLAB}/-/merge_requests/7"
        self.correct("--digest", d, "--ref", mr, "--dry-run", rc=1)
        listing = self.correct("--assets", str(assets), "--dry-run")
        self.assertIn(f"--digest {d} --ref {mr}", listing)
        self.assertIn("binding recorded", self.correct("--assets", str(assets), "--digest", d, "--ref", mr))
        aliases = {"frontend": "example"}
        self.assertEqual(correction.load_bindings(orch, str(self.ledger), aliases=aliases)[d], ("pr", GITLAB, "7"))
        with refs.change_input(orch, Namespace(cmd="land-check", ledger=str(self.ledger), assets=str(assets), ref=mr)):
            self.assertEqual(refs.current_change().corrections[d], ("pr", GITLAB, "7"))
        self.assertIsNone(correction.load_bindings(orch, str(self.ledger), aliases={})[d])
        self.assertIsNone(correction.bindings(orch, self.rows(), aliases={})[d])
        app = ("pr", "github.com/team/app", "8")
        self.assertTrue(correction.compatible(orch, dict(repo="frontend", ref="frontend#8"), app, ("example", aliases)))
        self.assertTrue(correction.compatible(orch, dict(repo="frontend", ref="app#8"), app, ("example", aliases)))
        self.assertFalse(correction.compatible(orch, dict(repo="frontend", ref="example#8"), app, ("example", aliases)))

    def test_later_remote_cannot_rehabilitate_unverified_or_legacy_claim(self):
        mr = f"https://{GITLAB}/-/merge_requests/7"
        self.git("remote", "set-url", "origin", ".")
        self.run_cmd("review-round", "--ref", GITLAB + "#7", "--run-id", "r0", "--base", self.base, "--head", self.head,
                     "--reviewer", "pool-b:engine-b@high", "--implementer", "engine-a",
                     "--evidence", "checks:green", "--result", "findings")
        legacy = dict(event="review-round", role="reviewer", repo="example", run_id="legacy",
                      result="findings", ref=GITLAB + "#7")
        with self.ledger.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(legacy) + "\n")
        self.git("remote", "set-url", "origin", f"https://{GITLAB}.git")
        old = self.ledger.read_bytes()
        for _, row in self.rows():
            out = self.correct("--digest", correction.digest(row), "--ref", mr, rc=1)
            self.assertIn("no correction written", out)
            self.assertIn("missing original repository", out)
        self.assertEqual(self.ledger.read_bytes(), old)

    def test_lock_drift_revalidates_before_writing(self):
        self.git("remote", "set-url", "origin", f"https://{GITLAB}.git")
        mr, issue = f"https://{GITLAB}/-/merge_requests/7", f"https://{GITLAB}/-/issues/7"
        orig_iter = store_mod.JsonlStore.iter_decisions
        conflict_fact = refs.resolve_ref(orch, issue, "example", [GITLAB])
        same_fact = refs.resolve_ref(orch, mr, "example", [GITLAB])
        for run_id, extra_fn, expected_rc, expected_text in (
            ("r1", lambda row, _d: row, 1, "select one uncertain row"),
            ("r2", lambda _r, d: dict(event=correction.EVENT, repo="example", row_digest=d,
                                      identity=conflict_fact, ts="2026-11-20T21:00:00+00:00"), 1, "conflicting correction"),
            ("r3", lambda _r, d: dict(event=correction.EVENT, repo="example", row_digest=d,
                                      identity=same_fact, ts="2026-11-20T21:00:00+00:00"), 0, "binding already recorded"),
        ):
            with self.subTest(drift=run_id):
                row = self._proven_row(GITLAB, GITLAB + "#7", run_id=run_id)
                d = correction.digest(row)
                self.ledger.write_text(json.dumps(row) + "\n")
                calls = [0]

                def drifted(store, *args, _row=row, _d=d, _fn=extra_fn, _calls=calls, **kwargs):
                    items = list(orig_iter(store, *args, **kwargs))
                    _calls[0] += 1
                    if _calls[0] == 2:
                        with open(store.path, "a", encoding="utf-8") as stream:
                            stream.write(json.dumps(_fn(_row, _d)) + "\n")
                    return iter(items)

                with patch.object(store_mod.JsonlStore, "iter_decisions", drifted):
                    out = self.correct("--digest", d, "--ref", mr, rc=expected_rc)
                self.assertIn(expected_text, out)
                self.assertGreaterEqual(calls[0], 3)
                self.assertEqual(len(self.rows()), 2)

    def test_split_storage_and_crash_recovery(self):
        self.git("remote", "set-url", "origin", f"https://{GITLAB}.git")
        mr, issue = f"https://{GITLAB}/-/merge_requests/7", f"https://{GITLAB}/-/issues/7"
        split_assets = self.root / "split.yaml"
        split_assets.write_text("preferences:\n  ledger:\n    layout: split\n", encoding="utf-8")
        split_ledger = self.root / "split.jsonl"
        self.run_cmd("review-round", "--assets", str(split_assets), "--ref", GITLAB + "#7", "--run-id", "split0",
                     "--base", self.base, "--head", self.head, "--reviewer", "pool-b:engine-b@high",
                     "--implementer", "engine-a", "--evidence", "checks:green", "--result", "findings",
                     ledger=split_ledger)
        entries = self.rows(split_ledger)
        self.assertEqual(len(entries), 1)
        split_d = correction.digest(entries[0][1])
        raw_lines = [json.loads(line) for line in split_ledger.read_text(encoding="utf-8").splitlines()]
        self.assertTrue(any("_ledger_order" in line for line in raw_lines))
        self.assertIn("binding recorded", self.correct("--assets", str(split_assets), "--digest", split_d,
                                                       "--ref", mr, ledger=split_ledger))
        self.assertIn("binding already recorded", self.correct("--assets", str(split_assets), "--digest", split_d,
                                                               "--ref", mr, ledger=split_ledger))
        bindings = correction.load_bindings(orch, str(split_ledger))
        self.assertEqual(bindings[split_d], ("pr", GITLAB, "7"))
        compact = reader.ranking_rows(orch, str(split_ledger))[0][1]
        self.assertEqual(correction.digest(compact), split_d)
        mr_target = {"ref_identity": refs.resolve_ref(orch, mr, "example", [GITLAB])}
        issue_target = {"ref_identity": refs.resolve_ref(orch, issue, "example", [GITLAB])}
        self.assertEqual(refs.classify_refs(orch, compact, mr_target, corrections=bindings), "same")
        self.assertEqual(refs.classify_refs(orch, compact, issue_target, corrections=bindings), "distinct")

        row = self._proven_row(GITLAB, GITLAB + "#7", run_id="r5")
        d = correction.digest(row)
        self.ledger.write_text(json.dumps(row) + "\n")
        before = self.ledger.read_bytes()
        with patch.object(store_mod.JsonlStore, "commit", side_effect=OSError("disk full")):
            out = self.correct("--digest", d, "--ref", mr, rc=1)
        self.assertIn("restore ledger access", out)
        self.assertEqual(self.ledger.read_bytes(), before)
        self.assertIn("binding recorded", self.correct("--digest", d, "--ref", mr))
        Path(str(self.ledger) + ".identity-cache.json").write_text("{corrupt", encoding="utf-8")
        after_write = self.ledger.read_bytes()
        self.assertIn("binding already recorded", self.correct("--digest", d, "--ref", mr))
        self.assertEqual(self.ledger.read_bytes(), after_write)
        self.assertEqual(correction.load_bindings(orch, str(self.ledger))[d], ("pr", GITLAB, "7"))

    def test_opaque_external_local_id_matching_ref_is_rejected(self):
        row = dict(
            event="review-round", role="reviewer", repo="example", run_id="r1", result="findings", ref="EX-7",
            ref_identity=dict(version=1, kind="local", namespace="example", local_id="EX-7", external="unverified"),
        )
        d = correction.digest(row)
        self.assertFalse(correction.compatible(orch, row, ("pr", REMOTE, "7"), ("example", {})))
        self.ledger.write_text(json.dumps(row) + "\n")
        listing = self.correct("--dry-run")
        self.assertIn("unsupported nonnumeric item ID", listing)
        self.assertNotIn("candidate:", listing)
        old = self.ledger.read_bytes()
        err = self.correct("--digest", d, "--ref", REMOTE + "#7", "--dry-run", rc=1)
        self.assertIn("unsupported nonnumeric item ID", err)
        self.correct("--digest", d, "--ref", REMOTE + "#7", rc=1)
        self.assertEqual(self.ledger.read_bytes(), old)
        forged = dict(event=correction.EVENT, repo="example", row_digest=d,
                      identity=refs.resolve_ref(orch, REMOTE + "#7", "example", [REMOTE]))
        self.assertIsNone(correction.bindings(orch, [(0, row), (1, forged)])[d])

    def test_schemeless_route_with_query_or_fragment_vetoes(self):
        self.git("remote", "set-url", "origin", f"https://{GITLAB}.git")
        mr, issue = f"https://{GITLAB}/-/merge_requests/7", f"https://{GITLAB}/-/issues/7"
        for bad_ref, allow_issue in (
            (f"{GITLAB}/-/issues/7?tab=1", True),
            (f"{GITLAB}/-/issues/7#note-1", True),
            ("gitlab.example/other/repo/-/issues/7?tab=1", False),
            (f"{GITLAB}/-/issues/7/merge_requests/7?tab=1", False),
        ):
            with self.subTest(bad_ref=bad_ref):
                row = self._proven_row(GITLAB, bad_ref)
                d = correction.digest(row)
                self.ledger.write_text(json.dumps(row) + "\n")
                old = self.ledger.read_bytes()
                listing = self.correct("--dry-run")
                self.assertNotIn(mr, listing)
                if allow_issue:
                    self.assertIn(issue, listing)
                else:
                    self.assertIn("contradictory or ambiguous row identity", listing)
                self.correct("--digest", d, "--ref", mr, "--dry-run", rc=1)
                self.correct("--digest", d, "--ref", mr, rc=1)
                self.assertEqual(self.ledger.read_bytes(), old)
        self.git("remote", "set-url", "origin", f"https://{REMOTE}.git")
        foreign = dict(event="review-round", repo="example", run_id="r1",
                       ref="github.com/other/repo/issues/8?tab=1", ref_identity=unverified("", item="8"))
        d = correction.digest(foreign)
        self.ledger.write_text(json.dumps(foreign) + "\n")
        self.correct("--digest", d, "--ref", REMOTE + "#8", "--dry-run", rc=1)
        forged = dict(event=correction.EVENT, repo="example", row_digest=d,
                      identity=refs.resolve_ref(orch, REMOTE + "#8", "example", [REMOTE]))
        self.assertIsNone(correction.bindings(orch, [(0, foreign), (1, forged)])[d])

    def test_truncated_flat_url_delimited_item_and_bad_tails_veto(self):
        for tail, repo_seg, accept_12, accept_120 in (
            ("12-files", "x" * 11, True, False),
            ("12-gar", "x" * 13, False, False),
            ("12-files-9", "x" * 9, False, False),
            ("12#commen", "x" * 10, True, False),
            ("12-fil", "x" * 13, True, False),
            ("12", "x" * 17, True, True),
        ):
            remote = f"gitlab.example/team/{repo_seg}"
            label_ref = f"https:-gitlab.example-team-{repo_seg}---merge_requests-{tail}"
            self.assertEqual(len(label_ref), 64, label_ref)
            self.git("remote", "set-url", "origin", f"https://{remote}.git")
            for item_id, expected in (("12", accept_12), ("120", accept_120)):
                with self.subTest(tail=tail, item_id=item_id):
                    host, path = remote.split("/", 1)
                    fact = dict(version=1, authority=host, repo_path=path, kind="unknown",
                                item_id=item_id, proof={"fetch": remote})
                    row = dict(event="review-round", role="reviewer", repo="example", run_id="r1",
                               result="findings", ref=label_ref, ref_identity=fact)
                    d = correction.digest(row)
                    self.ledger.write_text(json.dumps(row) + "\n")
                    old = self.ledger.read_bytes()
                    mr_url = f"https://{remote}/-/merge_requests/{item_id}"
                    self.assertIs(correction.compatible(orch, row, ("pr", remote, item_id), ("example", {})), expected)
                    self.correct("--digest", d, "--ref", mr_url, "--dry-run", rc=0 if expected else 1)
                    if not expected:
                        self.correct("--digest", d, "--ref", mr_url, rc=1)
                        self.assertEqual(self.ledger.read_bytes(), old)
        gh_repo = "github.com/team/" + "x" * 39
        gh_label = "https:-github.com-Team-" + "x" * 39 + "--"
        self.assertEqual(len(gh_label), 64)
        gh_row = dict(event="review-round", repo="example", run_id="r1", ref=gh_label,
                      ref_identity=dict(version=1, authority="github.com", repo_path="team/" + "x" * 39,
                                        kind="unknown", item_id="7", proof={"fetch": gh_repo}))
        self.assertTrue(correction.compatible(orch, gh_row, ("pr", gh_repo, "7"), ("example", {})))

    def test_whitespace_labels_and_conflicting_local_shown_ref(self):
        self.git("remote", "set-url", "origin", f"https://{GITLAB}.git")
        ws_issue = self._proven_row(GITLAB, " https:-gitlab.example-g-r---issues-7")
        self.assertFalse(correction.compatible(orch, ws_issue, ("pr", GITLAB, "7"), ("example", {})))
        self.assertTrue(correction.compatible(orch, ws_issue, ("issue", GITLAB, "7"), ("example", {})))
        for ws_pr in (" PR-7 ", "PR-7\n"):
            row = dict(event="review-round", repo="example", run_id="r1", ref=ws_pr)
            self.assertFalse(correction.compatible(orch, row, ("issue", GITLAB, "7"), ("example", {})))
            self.assertTrue(correction.compatible(orch, row, ("pr", GITLAB, "7"), ("example", {})))
        conflict_local = dict(
            event="review-round", repo="example", run_id="r1",
            ref=f"https://{REMOTE}/issues/9",
            ref_identity=dict(version=1, kind="local", namespace="example", local_id="PR-7", external="unverified"),
        )
        self.assertIn("conflicting route", correction.shown_ref(orch, conflict_local))
        self.assertFalse(correction.compatible(orch, conflict_local, ("pr", REMOTE, "7"), ("example", {})))
        conflict_repo = self._proven_row(GITLAB, "gitlab.example/other/repo/-/merge_requests/7")
        self.ledger.write_text(json.dumps(conflict_repo) + "\n")
        self.assertIn("contradictory or ambiguous row identity", self.correct("--dry-run"))

