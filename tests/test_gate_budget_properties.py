"""Finite identity oracle. Keep the first reduced CLI counterexamples in gate-budget/stories.json."""
from dataclasses import replace
import itertools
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
    values = list(itertools.product(*axes))
    random.Random(SEED).shuffle(values)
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
