"""Row-specific, append-only shadow corrections across both ledger projections."""

import json
import os
import shlex
import unittest
from argparse import Namespace
from pathlib import Path
from unittest.mock import patch

from tests._isolation import isolate_module, run_cli
from tests._orch_test_support import orch
from tests.test_behaviour import SKILL
from tests.test_land_receipts import ReceiptFixture

setUpModule = isolate_module
refs = orch._refs
correction = orch._sibling_module("orch_identity_corrections")
reader = orch._sibling_module("orch_selection_history")
REMOTE = "github.com/team/example"
REF = REMOTE + "#7"
FORK = "github.com/me/example"


def unverified(claim="", item="7", kind="unknown"):
    return dict(version=1, kind="unverified", item_kind=kind, item_id=item, claim=claim)


class Corrections(ReceiptFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.git("remote", "set-url", "origin", f"https://{REMOTE}.git")
        self.ref = "PR-7"
        self.target = {"ref_identity": refs.resolve_ref(orch, REF, "example", [REMOTE])}

    def rows(self):
        return [(i, row) for i, row in orch._ledger.backend(str(self.ledger)).iter_decisions() if row["event"] != "gate"]

    def correct(self, *args, rc=0):
        return self.cli("correct-identity", "--repo-dir", str(self.checkout), "--ledger", str(self.ledger), *args, rc=rc)

    def bind(self, row, identity=None):
        """Append the row a later release records; this one only proposes and validates it."""
        self.correct("--digest", correction.digest(row), "--ref", REF, "--dry-run")
        fact = identity or self.target["ref_identity"]
        with self.ledger.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(dict(event=correction.EVENT, repo="example", row_digest=correction.digest(row),
                                         identity=fact, ts="2026-11-20T21:00:00+00:00")) + "\n")

    def test_hash_labels_must_name_the_bound_repository(self):
        team = ("pr", REMOTE, "8")
        for ref in ("github.com-me-example#8", "gitlab.com-team-example#8", "me-example#8", "other#8",
                    "example-#8", "team-example-#8", "exam#8", "team#8"):
            row = dict(event="review-round", role="reviewer", repo="example", run_id="old", result="clean", ref=ref)
            with self.subTest(ref=ref):
                self.assertFalse(correction.compatible(orch, row, team, ("example", {})))
                event = dict(event=correction.EVENT, row_digest=correction.digest(row),
                             identity=refs.resolve_ref(orch, REMOTE + "#8", "example", [REMOTE]))
                self.assertIsNone(correction.bindings(orch, [(0, row), (1, event)])[correction.digest(row)])
        row = dict(event="review-round", repo="example", ref="github.com-me-example#8",
                   ref_identity=unverified("github.com-me-example", item="8"))
        self.assertFalse(correction.compatible(orch, row, team, ("example", {})))
        for ref in ("github.com-team-example#8", "github.com-Team-Example#8", "team-example#8", "example#8", "PR-8", "#8"):
            row = dict(event="review-round", repo="example", ref=ref)
            with self.subTest(ref=ref):
                self.assertTrue(correction.compatible(orch, row, team, ("example", {})))
        gitlab = ("pr", "gitlab.example/team/example", "8")
        for ref, ok in (("gitlab.example-team-example#8", True), ("team-example#8", True), ("example#8", True),
                        ("Team-Example#8", False), ("Example#8", False), ("example-#8", False)):
            row = dict(event="review-round", repo="example", ref=ref)
            with self.subTest(gitlab_ref=ref):
                self.assertIs(correction.compatible(orch, row, gitlab, ("example", {})), ok)

    def test_fork_listing_offers_only_the_named_repository(self):
        self.git("remote", "add", "fork", f"https://{FORK}.git")
        row = dict(event="review-round", role="reviewer", repo="example", run_id="old", result="clean",
                   ref="github.com-me-example#8")
        self.ledger.write_text(json.dumps(row) + "\n")
        listing = self.correct("--dry-run")
        self.assertIn(f"--ref '{FORK}#8'", listing)
        self.assertNotIn(f"--ref '{REMOTE}#8'", listing)
        self.correct("--digest", correction.digest(row), "--ref", REMOTE + "#8", "--dry-run", rc=1)

    def test_one_segment_repository_path_keeps_the_name_rule(self):
        for repo in ("git.example.com/example", "localhost/example", "host.example:8443/example"):
            key = ("pr", repo, "8")
            flat = repo.replace("/", "-")
            for ref, expected in (("example#8", True), (flat + "#8", True), ("example-#8", False),
                                  ("other#8", False), ("other-example#8", False), ("PR-8", True)):
                row = dict(event="review-round", repo="example", ref=ref)
                with self.subTest(repo=repo, ref=ref):
                    self.assertIs(correction.compatible(orch, row, key, ("example", {})), expected)

    def test_one_segment_remote_records_lists_and_validates(self):
        remote = "git.example.com/example"
        self.git("remote", "set-url", "origin", "git@git.example.com:example.git")
        self.ref = "example#5"
        output = self.record("run0", self.head, "--full")
        self.assertIn("round: 1/3", output)
        mr, issue = (f"https://{remote}/-/{route}/5" for route in ("merge_requests", "issues"))
        self.assertIn(f"candidates: {mr}, {issue};", output)
        (_, row), = self.rows()
        self.assertEqual(row["ref_identity"], unverified("example", item="5"))
        other = dict(row, ref="other#5", run_id="other", ref_identity=unverified("other", item="5"))
        with self.ledger.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(other) + "\n")
        listing = self.correct("--dry-run")
        for candidate in (mr, issue):
            self.assertIn(f"--digest {correction.digest(row)} --ref {candidate}", listing)
        self.assertIn("skipped: review-round", listing)
        self.assertNotIn(correction.digest(other), listing)
        old = self.ledger.read_bytes()
        self.assertIn("binding valid", self.correct("--digest", correction.digest(row), "--ref", mr, "--dry-run"))
        self.correct("--digest", correction.digest(other), "--ref", mr, "--dry-run", rc=1)
        self.assertEqual(old, self.ledger.read_bytes())

    def test_bind_missing_kind_by_digest_only(self):
        for authority in ("host:443", "host:80", "forge.test:8443"):
            repo = authority + "/team/example"
            for kind in ("pr", "issue"):
                url = correction.label(repo, "7", kind)
                self.assertEqual(refs._claim(orch, url), (repo, kind, "7"))
        remote = "forge.test/team/example"
        self.git("remote", "set-url", "origin", f"https://{remote}.git")
        self.ref = remote + "#7"
        self.record("run0", self.head)
        (_, row), = self.rows()
        old = self.ledger.read_bytes()
        args = ("--digest", correction.digest(row), "--ref")
        mr, issue = (f"https://{remote}/-/{route}/7" for route in ("merge_requests", "issues"))
        listing = self.correct("--dry-run")
        for choice in (mr, issue):
            self.assertIn("--ref " + choice, listing)
            self.assertIn("binding valid", self.correct(*args, choice, "--dry-run"))
        for wrong in (self.ref, mr[:-1] + "8", REF):
            self.correct(*args, wrong, rc=1)
        self.assertEqual(old, self.ledger.read_bytes())
        self.assertIn("binding recorded", self.correct(*args, mr))
        self.assertIn("already recorded", self.correct(*args, mr))
        self.correct(*args, issue, rc=1)
        self.assertTrue(self.ledger.read_bytes().startswith(old))
        self.assertEqual(len(self.rows()), 2)
        for _ in range(2):
            compact = reader.ranking_rows(orch, str(self.ledger))[0][1]
            self.assertEqual(correction.digest(compact), correction.digest(row))
            bindings = correction.load_bindings(orch, str(self.ledger))
            for url, answer in ((mr, "same"), (issue, "distinct")):
                target = {"ref_identity": refs.resolve_ref(orch, url, "example", [remote])}
                self.assertEqual(refs.classify_refs(orch, compact, target, corrections=bindings), answer)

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
        self.assertIn("binding valid", self.correct(*args, "--dry-run"))
        self.assertIn("not available yet", self.correct(*args, rc=1))
        self.assertEqual(old, self.ledger.read_bytes())
        self.bind(row)
        self.assertIn("binding already recorded", self.correct(*args, "--dry-run"))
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
        # Only an uncertain row keeps its source digest in the compact history.
        kept = [(r["run_id"], isinstance(r, correction.RowProjection)) for _, r in reader.ranking_rows(orch, path)]
        self.assertEqual(kept, [("run0", True), ("run1", False)])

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
        self.bind(raw[0])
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
        self.bind(row)
        self.git("remote", "add", "other", "https://github.com/other/example.git")
        self.assertIn("matching fetch-proven item", self.correct(*args, "--ref", "github.com/other/example#7", rc=1))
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

    def test_listing_and_binding_stay_within_the_checkout_project(self):
        mine = dict(event="review-round", repo="example", ref="PR-7", run_id="mine")
        theirs = dict(event="review-round", repo="frontend", ref="PR-7", run_id="theirs")
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in (theirs, mine)))
        listing = self.correct("--dry-run")
        self.assertNotIn("theirs", listing)
        self.assertIn("candidate: review-round - mine repo=example ref=PR-7 | orch.py correct-identity", listing)
        self.assertIn(f"--digest {correction.digest(mine)} --ref '{REF}'", listing)
        self.assertIn("row of project frontend", self.correct("--digest", correction.digest(theirs), "--dry-run"))
        old = self.ledger.read_bytes()
        self.assertIn("belongs to another project", self.correct("--digest", correction.digest(theirs), "--ref", REF, rc=1))
        self.assertEqual(old, self.ledger.read_bytes())
        args = ("--digest", correction.digest(mine))
        self.assertIn("no correction written", self.correct(*args, "--ref", REF, rc=1))
        self.assertEqual(old, self.ledger.read_bytes())
        self.bind(mine)
        self.git("remote", "add", "other", "https://github.com/other/example.git")
        self.assertIn("conflicting correction",
                      self.correct(*args, "--ref", "github.com/other/example#7", "--dry-run", rc=1))

    def test_bindings_agree_with_the_project_claims_kind_and_number(self):
        team, fork = ("pr", REMOTE, "7"), ("pr", FORK, "7")
        claimed = dict(repo="example", ref="github.com-team-example#7", ref_identity=unverified(REMOTE))
        flat = dict(repo="example", ref="https:-github.com-team-example-pull-8")
        unknown = dict(repo="example", ref="https:-github.com-team-example-pull-8-files", ref_identity=unverified(item=""))
        cases = [
            (claimed, team, True), (claimed, fork, False), (claimed, ("pr", REMOTE, "8"), False),
            (dict(claimed, ref_identity=unverified("github.com/Team/Example")), team, True),
            (dict(claimed, ref_identity=unverified("team/example")), team, True),
            (dict(claimed, ref_identity=unverified("team/example")), fork, False),
            (dict(repo="example", ref="team/example#7"), fork, False),
            (dict(repo="example", ref="https://github.com/team/example/pull/7",
                  ref_identity=unverified(REMOTE, kind="pr")), fork, False),
            (flat, ("pr", REMOTE, "8"), True), (flat, ("pr", REMOTE, "9"), False), (flat, ("pr", FORK, "8"), False),
            (unknown, ("pr", REMOTE, "8"), True), (unknown, ("pr", REMOTE, "9"), False),
            (dict(repo="example", ref="PR-7"), ("issue", REMOTE, "7"), False),
            (dict(claimed, ref_identity=unverified(kind="issue")), team, False),
        ]
        for row, key, expected in cases:
            with self.subTest(row=row, key=key):
                self.assertIs(correction.compatible(orch, row, key), expected)
        self.assertFalse(correction.compatible(orch, dict(claimed, repo="frontend"), team, ("example", {})))
        self.assertTrue(correction.compatible(orch, dict(claimed, repo="frontend"), team, ("example", {"frontend": "example"})))
        row = dict(claimed, event="review-round")
        forged = dict(event=correction.EVENT, row_digest=correction.digest(row),
                      identity=refs.resolve_ref(orch, FORK + "#7", "example", [FORK]))
        self.assertIsNone(correction.bindings(orch, list(enumerate([row, forged])))[correction.digest(row)])

    def test_flattened_url_requires_the_whole_route_and_one_path_split(self):
        for route, target in [
            ("example-app-issues-8", ("pr", "github.com/team/example-app", "8")),
            ("example-app-pull-8", ("pr", REMOTE, "8")),
            ("example-pull-8", ("issue", REMOTE, "8")),
            ("example-issues-8", ("pr", REMOTE, "8")),
            ("example-pull-8-files-9", ("pr", REMOTE, "9")),
            ("example-issues-8-pull-8", ("pr", REMOTE, "8")),
            ("example-pull-8-issues-8", ("pr", REMOTE, "8")),
            ("example-app-pull-8", ("pr", REMOTE + "-app", "8")),
            ("example-app-pull-8", ("pr", "github.com/team-example/app", "8")),
            ("example-8", ("pr", REMOTE, "8")),
        ]:
            row = dict(event="review-round", role="reviewer", repo="example",
                       run_id="old", result="clean", ref="https:-github.com-team-" + route)
            with self.subTest(route=route, target=target):
                self.assertFalse(correction.compatible(orch, row, target, ("example", {})))
        for route, kind in (("pull", "pr"), ("pulls", "pr"), ("pull-requests", "pr"),
                            ("merge_requests", "pr"), ("issues", "issue")):
            row = dict(repo="example", ref=f"https:-github.com-Team-Example-{route}-8")
            self.assertTrue(correction.compatible(orch, row, (kind, REMOTE, "8")))
        truncated = "https:-github.com-team-" + "x" * 34 + "-pull-8"
        self.assertEqual(len(truncated), 64)
        self.assertFalse(correction.compatible(orch, {"ref": truncated}, ("pr", "github.com/team/" + "x" * 34, "8")))
        row = dict(repo="example", ref="https:-github.com-team-example-pull-8", ref_identity=unverified(item="9"))
        self.assertFalse(correction.compatible(orch, row, ("pr", REMOTE, "9")))

    def test_legacy_corpus_shapes_stay_unresolved_in_both_projections(self):
        entries = []
        for route, count in (("issues", 66), ("pull", 23)):
            for index in range(count):
                number = str(1000 + index)
                row = dict(event="review-round", role="reviewer", repo="example", result="clean",
                           run_id=f"{route}-{index}", ref=f"https:-github.com-team-example-app-{route}-{number}")
                repo = (REMOTE, REMOTE + "-app", "github.com/team-example/app")[index % 3]
                fact = refs.resolve_ref(orch, repo + "#" + number, "example", [repo])
                entries.extend([row, dict(event=correction.EVENT, row_digest=correction.digest(row), identity=fact)])
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in entries))
        path = str(self.ledger)
        expected = {correction.digest(row): None for row in entries[::2]}
        self.assertEqual(correction.bindings(orch, self.rows()), expected)
        for _ in range(2):
            bindings = correction.load_bindings(orch, path)
            self.assertEqual(bindings, expected)
            for (_, compact), event in zip(reader.ranking_rows(orch, path), entries[1::2], strict=True):
                target = {"ref_identity": event["identity"]}
                self.assertEqual(refs.classify_refs(orch, compact, target, corrections=bindings), "unresolved")

    def test_flattened_proposals_and_dry_run_use_the_same_route(self):
        self.git("remote", "add", "app", f"https://{REMOTE}-app.git")
        for route, target, valid in [
            ("example-app-issues-8", REMOTE + "-app#8", False),
            ("example-app-pull-8", REMOTE + "#8", False),
            ("example-pull-8", f"https://{REMOTE}/issues/8", False),
            ("example-issues-8", REMOTE + "#8", False),
            ("example-pull-8", REMOTE + "#8", True),
            ("example-issues-8", f"https://{REMOTE}/issues/8", True),
        ]:
            row = dict(event="review-round", repo="example", ref="https:-github.com-team-" + route)
            self.ledger.write_text(json.dumps(row) + "\n")
            old = self.ledger.read_bytes()
            args = ("--ref", target, "--digest", correction.digest(row))
            with self.subTest(route=route, target=target):
                self.assertEqual(target in self.correct("--dry-run"), valid)
                listing = self.correct("--ref", target, "--dry-run")
                self.assertEqual("candidate:" in listing, valid)
                output = self.correct(*args, "--dry-run", rc=0 if valid else 1)
                self.assertEqual("binding valid" in output, valid)
                self.correct(*args, rc=1)
                self.assertEqual(self.ledger.read_bytes(), old)
                fact = refs.resolve_ref(orch, target, "example", [REMOTE, REMOTE + "-app"])
                event = dict(event=correction.EVENT, row_digest=correction.digest(row), identity=fact)
                bindings = correction.bindings(orch, [(0, row), (1, event)])
                verdict = refs.classify_refs(orch, row, {"ref_identity": fact}, corrections=bindings)
                self.assertEqual(verdict, "same" if valid else "unresolved")

    def test_retry_candidates_follow_the_project_and_the_claim(self):
        def advice(ref, project, argv):
            args = Namespace(cmd="review-round", ref=ref, repo_dir=str(self.checkout), _identity_argv=argv)
            return correction.retry(refs.Change(orch, args), project)

        self.git("remote", "add", "fork", f"https://{FORK}.git")
        for label, expected in (("github.com-me-example#9", FORK + "#9;"), ("other#9", "none (")):
            self.assertIn("candidates: " + expected, advice(label, "example", ("review-round", "--ref", label)))
        self.git("remote", "remove", "fork")
        self.assertIn(f"candidates: {REMOTE}#9;", advice("PR-9", "example", ("review-round", "--ref", "PR-9")))
        self.assertIn("candidates: none", advice("PR-9", "other", ("review-round", "--ref", "PR-9")))
        url = "https://user:secret@github.com/other/example/pull/7"
        text = advice(url, "example", ("review-round", "--re", url, "--run-id", "r0"))
        self.assertIn("candidates: none", text)
        self.assertNotIn("secret", text)
        self.assertIn('--re "${FULL_REF:?}" --run-id r0', text)

    def test_cached_index_matches_the_full_stream(self):
        target = dict(event="review-round", repo="example", ref="PR-7", run_id="old")
        key = correction.digest(target)
        fact = self.target["ref_identity"]
        archive = Path(str(self.ledger) + ".archive-0000000000000001")
        archive.write_text(json.dumps(target) + "\n" + json.dumps({"event": "usage", "ref": "PR-7"}) + "\n")
        bound = json.dumps(dict(event=correction.EVENT, repo="example", row_digest=key, identity=fact))
        self.ledger.write_text(bound.replace('"identity-correction"', '"\\u0069dentity-correction"') + "\n")
        path = str(self.ledger)

        def same():
            full = correction.bindings(orch, list(orch._ledger.backend(path).iter_decisions()))
            for _ in range(2):
                cached = correction.load_bindings(orch, path)
                self.assertEqual((dict(cached), cached.hints), (dict(full), full.hints))
            return full

        self.assertEqual(same()[key], refs._decode(orch, self.target))
        with self.ledger.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(dict(target, run_id="later")) + "\n")
        same()
        other = refs.resolve_ref(orch, "github.com/other/example#7", "example", ["github.com/other/example"])
        with self.ledger.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(dict(event=correction.EVENT, row_digest=key, identity=other)) + "\n")
        self.assertIsNone(same()[key])
        os.replace(self.ledger, str(self.ledger) + ".archive-0000000000000002")
        self.ledger.write_text(json.dumps(dict(target, run_id="new")) + "\n")
        same()
        with (patch.object(orch._ledger, "installed_skill_version", return_value="next"),
              patch.object(correction, "_segment", wraps=correction._segment) as scans):
            same()
        # A release recomputes the named rows only; cached archives are not rescanned for corrections.
        self.assertEqual(scans.call_count, 2)
        Path(path + ".identity-cache.json").write_text("{", encoding="utf-8")
        same()
        with patch.dict(os.environ, {"AO_LEDGER_CACHE": "0"}):
            self.assertIsNone(same()[key])

    def test_correction_rows_are_not_ledger_gaps_or_attempts(self):
        self.record("run0", self.head, result="findings")
        self.bind(self.rows()[0][1])
        self.assertIn(correction.EVENT, orch._ledger.NON_ATTEMPT_EVENTS)
        result = run_cli(SKILL / "scripts/orch.py", "ledger-check", "--ledger", str(self.ledger),
                         cwd=self.root, env=self.env, capture_output=True, text=True)
        self.assertEqual((result.returncode, result.stdout), (0, "ok: no ledger gaps found\n"))
