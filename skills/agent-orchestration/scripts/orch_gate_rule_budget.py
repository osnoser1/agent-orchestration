"""Ordinary spend projection for contract tests."""

import orch_gate_contract as c


def counts(identity: c.Identity, legacy_match: bool) -> bool:
    if identity.relation is c.SameItem.UNRESOLVED:
        return legacy_match
    return identity.relation is c.SameItem.SAME


def evaluate_budget(spend: c.Spend) -> c.Budget | c.Problem:
    if spend.count < 0 or spend.limit < 1:
        return c.Problem(c.GateFailure.UNKNOWN, c.Fact.COUNT if spend.count < 0 else c.Fact.LIMIT)
    remaining = max(0, spend.limit - spend.count)
    if remaining:
        return c.Budget(spend.count, remaining, c.Phase.ORDINARY, None)
    return c.Budget(spend.count, 0, c.Phase.CAPPED, c.Blocker.LIMIT)
