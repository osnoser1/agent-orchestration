"""Pure gate contract before any command consumes it."""

from dataclasses import FrozenInstanceError, replace
from itertools import permutations
from pathlib import Path
import sys
from types import SimpleNamespace
from typing import get_args
import unittest
from unittest.mock import Mock, patch

SCRIPTS_DIR = str(Path(__file__).resolve().parents[1] / "skills/agent-orchestration/scripts")

with patch.object(sys, "path", [SCRIPTS_DIR, *sys.path]):
    import orch_gate_contract as c
    import orch_gate_core as core
    import orch_gate_rule_budget as budget


SAME = c.Identity(c.SameItem.SAME, c.Reason.VERIFIED)
DISTINCT = c.Identity(c.SameItem.DISTINCT, c.Reason.DIFFERENT)
UNKNOWN = c.Identity(c.SameItem.UNRESOLVED, c.Reason.MISSING_PROOF)
CONFLICT = c.Identity(c.SameItem.UNRESOLVED, c.LabelConflict("X", "Y"))
KEY = c.Key(c.ObligationKind.CHECK, ("item", "cycle", "base", "head", "lint"), ("brief", "run"))
WORK = c.Obligation(KEY, "reviewer", 1)
PROOF = c.GateEvidence(KEY, "reviewer", SAME)
CLEAR = c.Verified()
BASE = c.Evaluation(budget.evaluate_budget(c.Spend(1, 3)), CLEAR, CLEAR, CLEAR, CLEAR)


class DerivedEvidence(c.GateEvidence):
    __slots__ = ()


def decide(*work, evidence=(), **changes):
    return core._combine(replace(BASE, coverage=c.Verified(work), **changes), evidence)


class ContractTests(unittest.TestCase):
    def test_closed_answers(self):
        self.assertEqual(set(get_args(c.Answer)), {
            c.Inapplicable, c.Problem, c.Verified, c.Denied, c.Stop, c.Budget,
        })
        self.assertEqual(decide(), c.Continue())
        with self.assertRaises(TypeError):
            c.Denied("arbitrary text")
        for rule in c.Rule:
            result = core._combine(replace(BASE, **{rule.name.lower(): None}))
            self.assertEqual(result, c.GateHold(c.GateFailure.MISSING, rule))
        problems = (c.Problem(kind, c.Fact.HEAD) if kind in (c.GateFailure.MISSING, c.GateFailure.UNKNOWN)
                    else c.Problem(kind) for kind in c.GateFailure)
        for missing in (None, "ok", 42, *problems):
            with self.subTest(missing=missing):
                result = decide(external=missing)
                self.assertIsInstance(result, c.GateHold)
                self.assertEqual(result.rule, c.Rule.EXTERNAL)
        self.assertIsInstance(decide(budget=CLEAR), c.GateHold)
        self.assertIsInstance(decide(eligibility=BASE.budget), c.GateHold)
        with patch.object(core, "budget_rule", None):
            self.assertIsInstance(core._combine(BASE), c.GateHold)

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

    def test_combine_requires_frozen_evidence(self):
        facts = c.GateObservation(c.Spend(1, 3), "peer", ("peer",), (WORK,), "H", "origin", c.CheckFacts(), c.CheckFacts())
        fake = SimpleNamespace(key=KEY, authority="reviewer", identity=SimpleNamespace(relation=c.SameItem.SAME))
        for operation in c.Operation:
            self.assertEqual(core.combine(operation, facts), c.Need(WORK))
            self.assertEqual(core.combine(operation, facts, (PROOF,)), c.Continue())
            for evidence in ((fake,), [PROOF], (PROOF, fake), (DerivedEvidence(KEY, "reviewer", SAME),)):
                with self.subTest(operation=operation, evidence=evidence), self.assertRaises(TypeError):
                    core.combine(operation, facts, evidence)

    def test_evidence_needs_exact_key_and_authority(self):
        for wrong in (replace(KEY, kind=c.ObligationKind.FINDING), replace(KEY, scope=("other",)),
                      replace(KEY, origin=("other",))):
            self.assertEqual(decide(WORK, evidence=(replace(PROOF, key=wrong),)), c.Need(WORK))
        self.assertEqual(decide(WORK, evidence=(replace(PROOF, authority="other"),)), c.Need(WORK))
        self.assertEqual(decide(WORK, evidence=(PROOF,)), c.Continue())

    def test_topological_order_and_progress_even_with_preexisting_parent_proof(self):
        first = replace(WORK, key=replace(KEY, scope=("a",)))
        early = replace(WORK, key=replace(KEY, scope=("z",)), position=0)
        parent = replace(WORK, key=replace(KEY, scope=("0",)), position=0,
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
        later = replace(WORK, key=replace(KEY, scope=("b",)), position=2)
        earlier = replace(WORK, key=replace(KEY, scope=("a",)), position=0, requires=(KEY,))
        self.assertEqual(decide(later, earlier, replace(WORK, position=3), evidence=(PROOF,)),
                         c.Need(earlier))

    def test_blank_authority_cannot_close_work(self):
        with self.assertRaises(ValueError):
            replace(WORK, authority="")
        self.assertIsInstance(decide(replace(WORK, key=replace(KEY, scope=()))), c.GateHold)

    def test_missing_before_conflict_then_stable_key(self):
        first, second = (replace(WORK, key=replace(KEY, scope=(s,), origin=())) for s in ("z", "zz"))
        duplicate = replace(WORK, authority="other")
        for order in permutations((WORK, duplicate, first, second)):
            self.assertEqual(decide(*order), c.GateHold(c.GateFailure.MISSING, c.Rule.COVERAGE, first.key))

    def test_invalid_graph_holds_even_with_proof(self):
        other = replace(KEY, kind=c.ObligationKind.COVERAGE)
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
        facts = c.GateObservation(c.Spend(2, 3), "peer", ("peer",), (), "H", "origin", c.CheckFacts(), c.CheckFacts())
        baseline = core.evaluate_gate(c.Operation.LAND, facts)
        self.assertEqual(baseline, replace(BASE, budget=budget.evaluate_budget(facts.spend)))
        for changes, expected in (
            (dict(spend=c.Spend(2, 2)), dict(budget=c.Budget(2, 0, c.Phase.CAPPED, c.Blocker.LIMIT))),
            (dict(family="author"), dict(eligibility=c.Denied(c.Blocker.INELIGIBLE))),
            (dict(findings=(WORK,)), dict(findings=c.Verified((WORK,)))),
            (dict(checkout="F"), {}), (dict(remote="upstream"), {}), ({}, {}),
        ):
            actual = core.evaluate_gate(c.Operation.LAND, replace(facts, **changes))
            self.assertEqual(actual, replace(baseline, **expected))
        self.assertIsInstance(decide(budget=budget.evaluate_budget(c.Spend(2, 2))), c.Denied)

    def test_equal_position_uses_stable_key(self):
        a, b = WORK, replace(WORK, key=replace(KEY, kind=c.ObligationKind.COVERAGE))
        for pair in ((a, b), (b, a)):
            self.assertEqual(decide(*pair), c.Need(a))

    def test_final_stop_precedes_budget_denial(self):
        final = c.Stop(c.Blocker.BLOCKING_FINAL)
        self.assertEqual(decide(findings=final), final)
        self.assertEqual(decide(findings=final, budget=c.Denied(c.Blocker.LIMIT)), final)

    def test_evaluation_cannot_retain_mutable_answers(self):
        with self.assertRaises(TypeError):
            replace(BASE, coverage=[WORK])
        with self.assertRaises(FrozenInstanceError):
            BASE.coverage = None

    def test_budget_rejects_invalid_spend(self):
        for spend, fact in ((c.Spend(-1, 3), c.Fact.COUNT), (c.Spend(0, 0), c.Fact.LIMIT)):
            answer = budget.evaluate_budget(spend)
            self.assertIsInstance(answer, c.Problem)
            self.assertEqual(answer.failure, c.GateFailure.UNKNOWN)
            self.assertEqual(answer.missing, fact)

    def test_identity_hold_is_permutation_invariant(self):
        later = replace(CONFLICT, reason=c.LabelConflict("X", "Z"))
        missing = c.Identity(c.SameItem.UNRESOLVED, c.Reason.MISSING_PROJECT)
        conflict = replace(UNKNOWN, reason=c.Reason.CONTRADICTORY)
        for group, expected in (((UNKNOWN, conflict), conflict), ((later, UNKNOWN, CONFLICT), CONFLICT),
                                ((conflict, CONFLICT), CONFLICT), ((missing, conflict), missing),
                                ((missing, UNKNOWN, CONFLICT), missing)):
            for order in permutations(group):
                hold = c.GateHold(c.GateFailure.IDENTITY, identity=expected)
                self.assertEqual(decide(controlling=order), hold)
                self.assertEqual(decide(WORK, evidence=tuple(replace(PROOF, identity=i) for i in order)), hold)

    def test_missing_input_and_verified_projects_reach_renderer(self):
        for failure in (c.GateFailure.MISSING, c.GateFailure.UNKNOWN):
            with self.assertRaises(ValueError):
                c.Problem(failure)
        for fact in (c.Fact.HEAD, c.Fact.LEDGER, c.Fact.TARGET_POLICY):
            problem = c.Problem(c.GateFailure.MISSING, fact)
            self.assertEqual(decide(budget=problem).missing, fact)
        missing = c.Identity(c.SameItem.UNRESOLVED, c.Reason.MISSING_PROJECT, ("B", "A"))
        other = replace(missing, verified_candidates=("C", "A"))
        for order in permutations((missing, other)):
            self.assertEqual(decide(controlling=order).identity.verified_candidates, ("A", "B", "C"))
        with self.assertRaises(ValueError):
            replace(UNKNOWN, verified_candidates=("X",))

    def test_static_requirements_and_selection(self):
        select, land, rule = c.Operation.SELECT, c.Operation.LAND, c.Rule
        self.assertEqual(core._REQUIRED, {
            select: (rule.BUDGET, rule.ELIGIBILITY, rule.FINDINGS),
            land: (rule.BUDGET, rule.ELIGIBILITY, rule.COVERAGE, rule.FINDINGS, rule.EXTERNAL),
        })
        facts = c.GateObservation(c.Spend(1, 3), "author", ("peer",), (WORK,), "H", "origin", c.CheckFacts(), c.CheckFacts())
        answers = core.evaluate_gate(select, facts)
        self.assertEqual((answers.operation, answers.coverage, answers.external),
                         (select, c.Inapplicable(), c.Inapplicable()))
        self.assertEqual(core.combine(select, facts), c.Denied(c.Blocker.INELIGIBLE))
        self.assertEqual(core.combine(select, replace(facts, family="peer")), c.Need(WORK))
        stop = c.Stop(c.Blocker.REDESIGN)
        self.assertEqual(core.combine(select, replace(facts, coverage=c.CheckFacts(stop=stop.reason))), stop)
        with self.assertRaises(TypeError):
            replace(answers, operation="select")

    def test_required_budget_cannot_be_disclaimed(self):
        self.assertIsInstance(decide(budget=c.Inapplicable()), c.GateHold)
        facts = c.GateObservation(c.Spend(1, 2), "peer", ("peer",), (), "H", "origin", None, None)
        for op in (c.Operation.SELECT, c.Operation.LAND):
            answers = core.evaluate_gate(op, facts)
            self.assertEqual(answers.budget, budget.evaluate_budget(facts.spend))
            self.assertIsInstance(core._combine(replace(answers, budget=c.Inapplicable())), c.GateHold)
            with patch.object(core, "budget_rule", None):
                self.assertEqual(core.combine(op, facts).rule, c.Rule.BUDGET)
        self.assertEqual(core.combine(c.Operation.SELECT, facts), c.Continue())
        restricted = replace(facts, controlling=(CONFLICT,))
        self.assertEqual(core.combine(c.Operation.SELECT, restricted).identity, CONFLICT)
        self.assertEqual(core.combine(c.Operation.LAND, facts).rule, c.Rule.COVERAGE)

    def test_answer_reasons_reject_commands(self):
        command = "python3 orch.py land --merge 1056"
        for build in (c.Stop, c.Denied, c.Problem, c.GateHold, lambda value: replace(KEY, kind=value),
                      lambda value: replace(UNKNOWN, reason=value),
                      lambda value: replace(BASE.budget, denial=value)):
            with self.subTest(build=build), self.assertRaises(TypeError):
                build(command)

    def test_project_labels_round_trip_as_data(self):
        for label in ("Example Project", "Team's project", 'Project "A"; beta'):
            with self.subTest(label=label):
                reason = c.LabelConflict("other", label)
                hold = decide(controlling=(replace(CONFLICT, reason=reason),))
                self.assertEqual((hold.identity.reason.requested, hold.identity.reason.recorded),
                                 ("other", label))
                self.assertIsInstance(reason.recorded, c.ProjectLabel)
                self.assertEqual(c.Row(label, (label,)).project, label)
                missing = c.Identity(c.SameItem.UNRESOLVED, c.Reason.MISSING_PROJECT, (label,))
                self.assertEqual(decide(controlling=(missing,)).identity.verified_candidates, (label,))
                self.assertEqual(replace(KEY, scope=(label,)).scope, (label,))

    def test_empty_or_control_data_is_invalid(self):
        for value in ("", "  ", "a\nb", "a\x00b", "x\x7f", "a\x80b", "a\x85b",
                      "a\u2028b", "a\u2029b", "a\u202eb", "a\ud800b"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                c.LabelConflict("other", value)
            with self.assertRaises(ValueError):
                c.Row("project", (value,))

    def test_request_and_candidate_are_directional(self):
        request = c.Request(c.Row("X", ("41",)))
        candidate = c.Candidate(c.Row("Y", ("41",), project_verified=True))
        pair = c.Comparison(request, candidate)
        boundary = Mock(spec=c.IdentityBoundary)
        boundary.same_item.return_value = CONFLICT
        self.assertEqual(pair.resolve(boundary), CONFLICT)
        boundary.same_item.assert_called_once_with(request, candidate)
        self.assertEqual(pair.request.row.project, "X")
        self.assertEqual(pair.candidate.row.project, "Y")
        with self.assertRaises(TypeError):
            c.Comparison(candidate, request)


class ProductionGateTests(unittest.TestCase):
    def test_rejects_supplied_answers(self):
        for op in c.Operation:
            for changes in (dict(eligibility=c.Inapplicable()), dict(findings=c.Inapplicable()),
                            dict(budget=c.Budget(99, 5, c.Phase.ORDINARY, None)),
                            dict(budget=c.Budget(3, 0, c.Phase.CAPPED, None)),
                            dict(budget=BASE.budget)):
                with self.subTest(operation=op, changes=changes), self.assertRaises(TypeError):
                    core.combine(replace(BASE, operation=op, **changes))

    def test_final_finding_stops_from_observation(self):
        facts = c.GateObservation(c.Spend(3, 3), "peer", ("peer",), (), "H", "origin", None, None,
                                  blocking_final=True)
        for op in c.Operation:
            self.assertEqual(core.combine(op, facts), c.Stop(c.Blocker.BLOCKING_FINAL))

    def test_only_observed_checks_can_pass_and_stops_always_apply(self):
        facts = c.GateObservation(c.Spend(0, 3), "peer", ("peer",), (), "H", "origin", c.CheckFacts(), c.CheckFacts())
        for op in c.Operation:
            self.assertEqual(core.combine(op, facts), c.Continue())
            with self.assertRaises(TypeError):
                core.combine(op, BASE)
            for slot in ("coverage", "external"):
                stop = c.Stop(c.Blocker.REDESIGN)
                self.assertEqual(core.combine(op, replace(facts, **{slot: c.CheckFacts(stop=stop.reason)})), stop)
                for answer in (BASE.budget, CLEAR, c.Inapplicable(), stop, c.Denied(c.Blocker.LIMIT),
                               c.Problem(c.GateFailure.FAILED)):
                    with self.assertRaises(TypeError):
                        replace(facts, **{slot: answer})
