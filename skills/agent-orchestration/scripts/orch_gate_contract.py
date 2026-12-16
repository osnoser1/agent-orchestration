"""Values crossing the gate boundary. No command or backend handles."""

from dataclasses import dataclass, fields
from enum import Enum, auto
from typing import Protocol, get_args, get_origin


def _matches(value, expected):
    if get_origin(expected) is tuple:
        element, _ = get_args(expected)
        return type(value) is tuple and all(_matches(item, element) for item in value)
    return type(value) in (get_args(expected) or (expected,))


def _immutable(value):
    if type(value) is tuple:
        return all(_immutable(item) for item in value)
    return value is None or type(value) in (str, bool, int) or isinstance(value, (Enum, _Record))


class _Record:
    __slots__ = ()

    def __post_init__(self):
        for field in fields(self):
            if not _matches(getattr(self, field.name), field.type):
                raise TypeError(f"invalid gate fact: {field.name}")


@dataclass(frozen=True, slots=True)
class Row(_Record):
    project: str | None
    keys: tuple[str, ...]
    namespace: str | None = None
    local_id: str | None = None
    authority: str | None = None
    repo_path: str | None = None
    kind: str | None = None
    number: int | None = None
    project_verified: bool = False
    path_verified: bool = False
    kind_verified: bool = False
    on_lineage: bool | None = None
    verified_aliases: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Supplied(_Record):
    base: str | None = None
    head: str | None = None


@dataclass(frozen=True, slots=True)
class Resolved(_Record):
    target: str
    tip: str | None
    merge_base: str | None
    head: str | None
    tree: str | None


@dataclass(frozen=True, slots=True)
class Snapshot(_Record):
    request: Row
    supplied: Supplied
    resolved: Resolved
    rows: tuple[Row, ...]


class SameItem(Enum):
    SAME = "same"
    DISTINCT = "distinct"
    UNRESOLVED = "unresolved"


class Reason(Enum):
    VERIFIED = auto()
    DIFFERENT = auto()
    MISSING_PROJECT = auto()
    MISSING_PROOF = auto()
    CONTRADICTORY = auto()


@dataclass(frozen=True, slots=True)
class LabelConflict(_Record):
    requested: str
    recorded: str


@dataclass(frozen=True, slots=True)
class Identity(_Record):
    relation: SameItem
    reason: Reason | LabelConflict

    def __post_init__(self):
        super(Identity, self).__post_init__()
        expected = {Reason.VERIFIED: SameItem.SAME, Reason.DIFFERENT: SameItem.DISTINCT}
        if self.relation is not expected.get(self.reason, SameItem.UNRESOLVED):
            raise ValueError("inconsistent identity reason")


class IdentityBoundary(Protocol):
    def same_item(self, row_a: Row, row_b: Row) -> Identity: ...


@dataclass(frozen=True, slots=True, order=True)
class Key(_Record):
    kind: str
    scope: tuple[str, ...]
    origin: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Obligation(_Record):
    key: Key
    authority: str
    position: int
    requires: tuple[Key, ...] = ()


@dataclass(frozen=True, slots=True)
class GateEvidence(_Record):
    key: Key
    authority: str
    identity: Identity


class Rule(Enum):
    BUDGET = auto()
    ELIGIBILITY = auto()
    COVERAGE = auto()
    FINDINGS = auto()
    EXTERNAL = auto()


class GateFailure(Enum):
    MISSING = auto()
    CONFLICT = auto()
    FAILED = auto()
    UNKNOWN = auto()
    CYCLE = auto()
    IDENTITY = auto()


class Blocker(Enum):
    REDESIGN = auto()
    INELIGIBLE = auto()
    LIMIT = auto()
    BLOCKING_FINAL = auto()


@dataclass(frozen=True, slots=True)
class Inapplicable(_Record):
    pass


@dataclass(frozen=True, slots=True)
class Problem(_Record):
    failure: GateFailure


@dataclass(frozen=True, slots=True)
class Verified(_Record):
    obligations: tuple[Obligation, ...] = ()


@dataclass(frozen=True, slots=True)
class Denied(_Record):
    reason: Blocker


@dataclass(frozen=True, slots=True)
class Stop(_Record):
    reason: Blocker


@dataclass(frozen=True, slots=True)
class Spend(_Record):
    count: int
    limit: int


class Phase(Enum):
    ORDINARY = auto()
    CAPPED = auto()


@dataclass(frozen=True, slots=True)
class Budget(_Record):
    count: int
    remaining: int
    phase: Phase
    denial: Blocker | None
    attempt: str | None = None
    consumed: tuple[str, ...] = ()
    obligations: tuple[Obligation, ...] = ()

    @property
    def capped(self) -> bool:
        return self.phase is Phase.CAPPED


Answer = Inapplicable | Problem | Verified | Denied | Stop | Budget


@dataclass(frozen=True, slots=True)
class Evaluation(_Record):
    budget: Answer | None
    eligibility: Answer | None
    coverage: Answer | None
    findings: Answer | None
    external: Answer | None
    controlling: tuple[Identity, ...] = ()

    def __post_init__(self):
        """Leave unknown immutable rule answers to the combiner for a scoped hold."""
        if not _matches(self.controlling, tuple[Identity, ...]):
            raise TypeError("invalid controlling identities")
        if not all(_immutable(getattr(self, f.name)) for f in fields(self)):
            raise TypeError("gate answers must be immutable")


@dataclass(frozen=True, slots=True)
class GateHold(_Record):
    failure: GateFailure
    rule: Rule | None = None
    key: Key | None = None
    identity: Identity | None = None


@dataclass(frozen=True, slots=True)
class Need(_Record):
    obligation: Obligation


@dataclass(frozen=True, slots=True)
class Continue(_Record):
    """Proceed to the remaining checks."""


Decision = Stop | Denied | GateHold | Need | Continue
