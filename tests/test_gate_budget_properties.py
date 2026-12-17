"""Finite identity oracle. Keep the first reduced CLI counterexamples in gate-budget/stories.json."""
from dataclasses import replace
import itertools
import os
from pathlib import Path
import random
import sys
import unittest
from unittest.mock import patch

with patch.object(sys, "path", [str(Path(__file__).resolve().parents[1] / "skills/agent-orchestration/scripts"), *sys.path]):
    import orch_gate_contract as c
    import orch_gate_identity_scope as scope

SEED = 91008
LAYOUTS = ("P", "M", "Fk", "D", "Pp", "Dp", "Mp")


def samples():
    axes = (("checkout", "other", "wt-abc"), ("none", "verified", "unrelated"),
            ("both", "base", "unrelated", "unavailable", "rebased"), LAYOUTS,
            ("raw", "clean", "typed"), ("checkout", "wt-abc"))
    if os.getenv("AO_CONCURRENCY_TIER", "pr") in ("nightly", "weekly"):
        values = itertools.product(*axes)
    else:
        rng = random.Random(SEED)
        values = (tuple(rng.choice(axis) for axis in axes) for _ in range(32))
    for label, alias, lineage, layout, spelling, directory in values:
        verified = alias == "verified"
        aliases = ("checkout", label) if verified else ("unrelated",) if alias == "unrelated" else ()
        different = label != "checkout" and not verified
        keys = (spelling, "41")
        request = c.Row(label, keys, verified_aliases=aliases, project_verified=verified)
        old = c.Row("checkout", ("raw", "41"), on_lineage=None if lineage == "unavailable" else lineage == "both")
        if layout.startswith("P"):
            for ns, item in itertools.product(("checkout", "separate"), ("41", "42")):
                a = replace(request, namespace=label, local_id="41")
                b = replace(old, namespace=ns, local_id=item, keys=(item,))
                answer = ("distinct" if item == "42" else "conflict" if different else
                          "same" if ns == "checkout" else "distinct")
                yield (layout, directory, lineage, alias, spelling), a, b, answer
        else:
            proven = layout.startswith("M")
            typed = spelling == "typed"
            a = replace(request, authority="example.org", repo_path="team/repo", number=41,
                        kind="pr" if typed else None, path_verified=proven, kind_verified=typed and proven)
            for host, path, proof in itertools.product(("example.org", "else.org", None),
                                                       ("team/repo", "fork/repo", None), (False, True)):
                proof = proof and bool(host and path)
                b = replace(old, authority=host, repo_path=path, number=41, kind="pr",
                            path_verified=proof, kind_verified=proof)
                equal = (host, path) == ("example.org", "team/repo")
                if different and (equal or lineage == "both"):
                    answer = "conflict"
                elif different or (proven and proof and not equal):
                    answer = "distinct"
                elif proof and typed and proven:
                    answer = "same"
                else:
                    answer = "unresolved"
                yield (layout, directory, lineage, alias, spelling), a, b, answer


class IdentityProperties(unittest.TestCase):
    def test_cross_product(self):
        killed = set()
        for assignment, a, b, expected in samples():
            identity = scope.same_item(c.Request(a), c.Candidate(b))
            actual = "conflict" if isinstance(identity.reason, c.LabelConflict) else identity.relation.value
            if actual != expected:
                self.fail((SEED, assignment, a, b, expected, actual))
            for legacy in (False, True):
                count = expected == "same" or (expected in ("conflict", "unresolved") and legacy)
                for axis, want, got in (("count", count, scope.counts(identity, legacy)),
                                        ("authorize", expected == "same", scope.authorizes(identity))):
                    self.assertEqual(want, got, (SEED, assignment, a, b))
                    mutant = replace(identity, relation=c.SameItem.DISTINCT, reason=c.Reason.DIFFERENT) if got else (
                        c.Identity(c.SameItem.SAME, c.Reason.VERIFIED))
                    mutated = scope.counts(mutant, legacy) if axis == "count" else scope.authorizes(mutant)
                    if mutated != want:
                        killed.add((identity.relation, axis))
        self.assertEqual(killed, set(itertools.product(c.SameItem, ("count", "authorize"))))

    def test_lookup_mutant_and_alias_permutations(self):
        from argparse import Namespace
        from tests._orch_test_support import orch

        cap = orch._sibling_module("orch_review_cap")
        options = {"max_rounds": 2}
        before = dict(event="review-round", ref="EX-7", repo="checkout", run_id="first", result="findings")
        foreign = dict(before, repo="other", run_id="late", result="clean")
        renamed = dict(before, repo="wt-abc")
        bound = dict(renamed, event="select-receipt", run_id="third")

        def evaluate(cmd, directory, project, rows, aliases=None, mutant=False):
            args = Namespace(cmd=cmd, repo_dir=directory, repo=project, ref="EX-7")
            assets = {"preferences": {"ledger": {"repo_aliases": aliases or {}}}}
            entries = [(i, r) for i, r in enumerate(rows) if not mutant or r["repo"] == project]
            with orch._refs.change_input(orch, args), patch.object(orch, "_project_options", return_value={}):
                snapshot = cap.history(orch, "unused", project, args.ref, assets, entries)
                count, current = cap.evaluate_scope(orch, snapshot, options)
                return count, current.conflict(), [r["run_id"] for r in snapshot[0]]

        for case, cmd in (("rnF0", "select"), ("rnF1", "review-round"), ("rnF2", "land-check")):
            for rows in ((before,), (before, bound), (bound, before)):
                observed = evaluate(cmd, "wt-abc", "wt-abc", rows)
                self.assertIn("map wt-abc to checkout", observed[1], (SEED, case))
                self.assertIsNone(evaluate(cmd, "wt-abc", "wt-abc", rows, mutant=True)[1])
            for rows in itertools.permutations((before, renamed, foreign)):
                results = [evaluate(cmd, directory, "checkout", rows, {"wt-abc": "checkout"})
                           for directory in ("checkout", "wt-abc")]
                self.assertEqual(results[0], results[1], (SEED, case, rows))
                self.assertEqual(results[0], (1, None, ["first"]), (SEED, case, rows))

    def test_quoted_verified_candidates(self):
        from argparse import Namespace
        from contextlib import redirect_stdout
        import io

        current = object.__new__(scope.Scope)
        current.verified = {"Example Project", "O'Brien"}
        current.directory = "wt-abc"
        current.change = Namespace(raw="EX-7", core=Namespace(_refs=Namespace(strip_url_credentials=str)))
        for plan in (False, True):
            with redirect_stdout(io.StringIO()) as data:
                action = current.missing(Namespace(plan=plan, risk="low", available=None))
            self.assertEqual(data.getvalue(), """verified projects: 'Example Project', 'O'"'"'Brien'\n""")
            self.assertIn('--repo-name "$CANONICAL_PROJECT"', action)
            self.assertNotIn("Example Project", action)

    def test_registry_projection_and_roles(self):
        from tests._orch_test_support import orch

        for label in ("unknown", " unknown ", "", None):
            self.assertIsNone(scope.project_label(orch, label))
        for label in (".", "..", "bad\tlabel", "bad\nlabel", "bad\u2028label", "bad\ud800label"):
            self.assertIsInstance(scope.project_label(orch, label), c.Problem)
        for label in (" Example Project ", "folder/Example Project", "dir\\Example Project/"):
            self.assertEqual(scope.project_label(orch, label), "Example Project")
        row = c.Row("Example Project", ("EX-7",))
        with self.assertRaises(TypeError):
            scope.same_item(c.Candidate(row), c.Request(row))

    def test_snapshot_normalizes_both_projects_and_holds_invalid_labels(self):
        from argparse import Namespace
        from tests._orch_test_support import orch

        args = Namespace(cmd="select", repo="checkout", ref="EX-7")
        with orch._refs.change_input(orch, args):
            current = scope.Scope(orch._refs.current_change(), "  dir/checkout  ", {})
            self.assertEqual(current.request.project, "checkout")
            for project in (" checkout ", "dir/checkout"):
                match = current.compare(dict(ref="EX-7", repo=project))
                self.assertEqual(match, scope.SAME)
            self.assertEqual(current.compare(dict(ref="EX-7", repo="unknown")).reason, c.Reason.MISSING_PROJECT)
            for label in (".", "..", "bad\tlabel"):
                bad = scope.Scope(orch._refs.current_change(), label, {})
                self.assertIsInstance(bad.problem, c.Problem)
                self.assertIsNone(bad.request.project)
                self.assertEqual(current.compare(dict(ref="EX-7", repo=label)).relation, c.SameItem.UNRESOLVED)
                self.assertIsInstance(current.problem, c.Problem)
                self.assertIn("single-line project basename", current.conflict())
