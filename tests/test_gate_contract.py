"""Pure gate contract before any command consumes it."""

from dataclasses import FrozenInstanceError, replace
from pathlib import Path
import sys
from typing import get_args
import unittest
from unittest.mock import patch

SCRIPTS_DIR = str(Path(__file__).resolve().parents[1] / "skills/agent-orchestration/scripts")

with patch.object(sys, "path", [SCRIPTS_DIR, *sys.path]):
    import orch_gate_contract as c
    import orch_gate_core as core
    import orch_gate_rule_budget as budget


SAME = c.Identity(c.SameItem.SAME, c.Reason.VERIFIED)
DISTINCT = c.Identity(c.SameItem.DISTINCT, c.Reason.DIFFERENT)
UNKNOWN = c.Identity(c.SameItem.UNRESOLVED, c.Reason.MISSING_PROOF)
CONFLICT = c.Identity(c.SameItem.UNRESOLVED, c.LabelConflict("X", "Y"))
KEY = c.Key("check", ("item", "cycle", "base", "head", "lint"), ("brief", "run"))
WORK = c.Obligation(KEY, "reviewer", 1)
PROOF = c.GateEvidence(KEY, "reviewer", SAME)
CLEAR = c.Verified()
BASE = c.Evaluation(budget.evaluate_budget(c.Spend(1, 3)), CLEAR, CLEAR, CLEAR, c.Inapplicable())


def decide(*work, evidence=(), **changes):
    return core.combine(replace(BASE, coverage=c.Verified(work), **changes), evidence)


class ContractTests(unittest.TestCase):
    def test_closed_answers(self):
        self.assertEqual(set(get_args(c.Answer)), {
            c.Inapplicable, c.Problem, c.Verified, c.Denied, c.Stop, c.Budget,
        })
        self.assertEqual(decide(), c.Continue())
        with self.assertRaises(TypeError):
            c.Denied("arbitrary text")
        for rule in c.Rule:
            result = core.combine(replace(BASE, **{rule.name.lower(): None}))
            self.assertEqual(result, c.GateHold(c.GateFailure.MISSING, rule))
        for missing in (None, "ok", 42, *(c.Problem(kind) for kind in c.GateFailure)):
            with self.subTest(missing=missing):
                result = decide(external=missing)
                self.assertIsInstance(result, c.GateHold)
                self.assertEqual(result.rule, c.Rule.EXTERNAL)
        self.assertIsInstance(decide(budget=CLEAR), c.GateHold)
        self.assertIsInstance(decide(eligibility=BASE.budget), c.GateHold)
        with patch.object(core, "budget_rule", None):
            self.assertIsInstance(core.combine(BASE), c.GateHold)

    def test_stop_survives_clean_update_and_missing_answers(self):
        stop = c.Stop(c.Blocker.REDESIGN)
        self.assertEqual(decide(budget=stop, eligibility=None, findings=CLEAR), stop)
        denial = c.Denied(c.Blocker.INELIGIBLE)
        self.assertEqual(decide(eligibility=denial, controlling=(CONFLICT,)), denial)

    def test_frozen_snapshot_keeps_explicitness(self):
        row = c.Row("project", ("41",), namespace="project", local_id="41")
        snapshot = c.Snapshot(row, c.Supplied(), c.Resolved("main", "T", "M", "H", "Q"), (row,))
        self.assertIsNone(snapshot.supplied.head)
        self.assertEqual(snapshot.resolved.head, "H")
        with self.assertRaises(FrozenInstanceError):
            snapshot.rows[0].project = "other"
        for build in (lambda: replace(row, keys=["41"]), lambda: replace(KEY, scope=([],)),
                      lambda: replace(snapshot, rows=[row]), lambda: c.Verified([WORK])):
            with self.assertRaises(TypeError):
                build()
        self.assertEqual(hash(snapshot), hash(replace(snapshot)))

    def test_evidence_needs_exact_key_and_authority(self):
        for wrong in (replace(KEY, kind="patch"), replace(KEY, scope=("other",)),
                      replace(KEY, origin=("other",))):
            self.assertEqual(decide(WORK, evidence=(replace(PROOF, key=wrong),)), c.Need(WORK))
        self.assertEqual(decide(WORK, evidence=(replace(PROOF, authority="other"),)), c.Need(WORK))
        self.assertEqual(decide(WORK, evidence=(PROOF,)), c.Continue())

    def test_topological_order_and_progress_even_with_preexisting_parent_proof(self):
        first = replace(WORK, key=replace(KEY, kind="a"))
        early = replace(WORK, key=replace(KEY, kind="z"), position=0)
        parent = replace(WORK, key=replace(KEY, kind="0"), position=0,
                         requires=(first.key, KEY))
        work = (parent, WORK, first, early)
        for order in (work, work[::-1]):
            for preclosed in (False, True):
                evidence = (replace(PROOF, key=parent.key),) if preclosed else ()
                for expected in (early, first, WORK) + (() if preclosed else (parent,)):
                    self.assertEqual(decide(*order, evidence=evidence), c.Need(expected))
                    evidence += (replace(PROOF, key=expected.key),)
                self.assertEqual(decide(*order, evidence=evidence), c.Continue())

    def test_closed_prerequisite_does_not_delay_an_earlier_ready_item(self):
        later = replace(WORK, key=replace(KEY, kind="b"), position=2)
        earlier = replace(WORK, key=replace(KEY, kind="a"), position=0, requires=(KEY,))
        self.assertEqual(decide(later, earlier, replace(WORK, position=3), evidence=(PROOF,)),
                         c.Need(earlier))

    def test_blank_authority_cannot_close_work(self):
        self.assertIsInstance(decide(replace(WORK, authority=""),
                                     evidence=(replace(PROOF, authority=""),)), c.GateHold)

    def test_invalid_graph_holds_even_with_proof(self):
        other = replace(KEY, kind="coverage")
        dependent = replace(WORK, requires=(other,))
        result = decide(dependent, evidence=(PROOF,))
        self.assertEqual((result.failure, result.key), (c.GateFailure.MISSING, other))
        cycle = decide(dependent, replace(WORK, key=other, requires=(KEY,)))
        self.assertEqual(cycle.failure, c.GateFailure.CYCLE)
        self.assertIn(cycle.key, (KEY, other))
        self.assertIsInstance(decide(WORK, replace(WORK, authority="other")), c.GateHold)

    def test_conflicting_reason_cannot_become_positive_proof(self):
        with self.assertRaises(ValueError):
            replace(CONFLICT, relation=c.SameItem.SAME)

    def test_identity_cells_and_reversed_classification_mutants(self):
        for identity, mutant, legacy, count, expected in (
            (SAME, DISTINCT, False, True, c.Continue()),
            (DISTINCT, SAME, True, False, c.Need(WORK)),
            (UNKNOWN, DISTINCT, True, True, c.GateHold(c.GateFailure.IDENTITY, identity=UNKNOWN)),
            (UNKNOWN, SAME, False, False, c.GateHold(c.GateFailure.IDENTITY, identity=UNKNOWN)),
        ):
            with self.subTest(identity=identity, legacy=legacy):
                self.assertEqual(budget.counts(identity, legacy), count)
                self.assertNotEqual(budget.counts(mutant, legacy), count)
                self.assertEqual(decide(WORK, evidence=(replace(PROOF, identity=identity),)), expected)
                self.assertNotEqual(decide(WORK, evidence=(replace(PROOF, identity=mutant),)), expected)

    def test_controlling_join_cannot_clear_even_with_zero_spend(self):
        for identity in (CONFLICT, UNKNOWN):
            self.assertEqual(decide(controlling=(identity,), budget=budget.evaluate_budget(c.Spend(0, 3))),
                             c.GateHold(c.GateFailure.IDENTITY, identity=identity))
        foreign = replace(PROOF, identity=DISTINCT)
        self.assertEqual(decide(WORK, evidence=(foreign, PROOF)), c.Continue())
        self.assertEqual(decide(controlling=(DISTINCT,)), c.Continue())

    def test_one_fact_changes_only_its_answer_before_combination(self):
        def answers(limit=3, family="peer", findings=(), checkout="H", remote="origin"):
            eligibility = CLEAR if family != "author" else c.Denied(c.Blocker.INELIGIBLE)
            return (budget.evaluate_budget(c.Spend(2, limit)), eligibility, c.Verified(findings))

        baseline = answers()
        for changes, changed in ((dict(limit=2), [0]), (dict(family="author"), [1]),
                                 (dict(findings=(WORK,)), [2]), (dict(checkout="F"), []),
                                 (dict(remote="upstream"), []), ({}, [])):
            actual = answers(**changes)
            self.assertEqual([i for i, answer in enumerate(actual) if answer != baseline[i]], changed)
        self.assertEqual(answers(limit=2)[0].remaining, 0)
        self.assertTrue(answers(limit=2)[0].capped)
        self.assertIsInstance(decide(budget=answers(limit=2)[0]), c.Denied)
