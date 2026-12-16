"""Combine required evaluations before handing off to external checks."""

import orch_gate_contract as c

try:
    import orch_gate_rule_budget as budget_rule
except ImportError:
    budget_rule = None


def _invalid(rule, answer):
    if answer is None or (rule is c.Rule.BUDGET and budget_rule is None):
        return c.GateHold(c.GateFailure.MISSING, rule)
    if type(answer) is c.Problem:
        return c.GateHold(answer.failure, rule)
    expected = c.Budget if rule is c.Rule.BUDGET else c.Verified
    if type(answer) not in (expected, c.Inapplicable):
        return c.GateHold(c.GateFailure.UNKNOWN, rule)
    return None


def _order(work, closed):
    pending = {key: set(item.requires) for key, item in work.items()}
    missing = {key for deps in pending.values() for key in deps if key not in work}
    if missing:
        return c.GateHold(c.GateFailure.MISSING, key=min(missing))
    ordered = []
    while pending:
        ready = [work[key] for key, deps in pending.items() if not deps]
        if not ready:
            key = min(pending)
            seen = set()
            while key not in seen:
                seen.add(key)
                key = min(pending[key])
            return c.GateHold(c.GateFailure.CYCLE, key=key)
        item = min(ready, key=lambda item: (item.key not in closed, item.position, item.key))
        ordered.append(item)
        del pending[item.key]
        for deps in pending.values():
            deps.discard(item.key)
    return tuple(ordered)


def _outstanding(work, evidence):
    closed = set()
    unresolved = {}
    for proof in evidence:
        item = work.get(proof.key)
        if item is None or proof.authority != item.authority:
            continue
        if proof.identity.relation is c.SameItem.SAME:
            closed.add(item.key)
        elif proof.identity.relation is c.SameItem.UNRESOLVED:
            unresolved.setdefault(item.key, proof.identity)
    ordered = _order(work, closed)
    if isinstance(ordered, c.GateHold):
        return ordered
    for item in ordered:
        if item.key in closed:
            continue
        if item.key in unresolved:
            return c.GateHold(c.GateFailure.IDENTITY, identity=unresolved[item.key])
        return c.Need(item)
    return c.Continue()


def _complete_obligation(item):
    key = item.key
    return (key.scope and key.origin and all(part.strip() for part in
            (key.kind, *key.scope, *key.origin, item.authority)))


def combine(inputs: c.Evaluation, evidence: tuple[c.GateEvidence, ...] = ()) -> c.Decision:
    required = (
        (c.Rule.BUDGET, inputs.budget),
        (c.Rule.ELIGIBILITY, inputs.eligibility),
        (c.Rule.COVERAGE, inputs.coverage),
        (c.Rule.FINDINGS, inputs.findings),
        (c.Rule.EXTERNAL, inputs.external),
    )
    for _, answer in required:
        if type(answer) is c.Stop:
            return answer
    for _, answer in required:
        if type(answer) is c.Denied:
            return answer
        if type(answer) is c.Budget and answer.denial is not None:
            return c.Denied(answer.denial)
    work = {}
    for rule, answer in required:
        invalid = _invalid(rule, answer)
        if invalid:
            return invalid
        if isinstance(answer, (c.Verified, c.Budget)):
            for item in answer.obligations:
                if not _complete_obligation(item):
                    return c.GateHold(c.GateFailure.MISSING, rule, item.key)
                if item.key in work and work[item.key] != item:
                    return c.GateHold(c.GateFailure.CONFLICT, rule, item.key)
                work[item.key] = item
    for identity in inputs.controlling:
        if identity.relation is c.SameItem.UNRESOLVED:
            return c.GateHold(c.GateFailure.IDENTITY, identity=identity)
    return _outstanding(work, evidence)
