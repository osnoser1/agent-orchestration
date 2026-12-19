"""Values crossing the gate boundary. No command or backend handles."""

from dataclasses import dataclass, fields
from enum import Enum, auto
from typing import Protocol, get_args, get_origin


class IdentityValue(str):
    """Opaque data. Renderers quote it when constructing a shell argument."""

    __slots__ = ()

    def __new__(cls, value):
        if not isinstance(value, str):
            raise TypeError("expected text")
        if not value.strip() or any(ord(ch) < 32 or 127 <= ord(ch) <= 159 for ch in value):
            raise ValueError("empty identity or control character")
        value.encode("utf-8", errors="strict")
        if value.splitlines() != [value] or any(
                ord(ch) > 159 and not ch.isprintable() and not ch.isspace() for ch in value):
            raise ValueError("invalid identity line or format character")
        return super().__new__(cls, value)


class ProjectLabel(IdentityValue):
    __slots__ = ()


def _typed_data(value, expected):
    if get_origin(expected) is tuple and type(value) is tuple:
        element, _ = get_args(expected)
        return tuple(_typed_data(item, element) for item in value)
    if isinstance(value, str):
        for kind in get_args(expected) or (expected,):
            if kind in (IdentityValue, ProjectLabel):
                return kind(value)
    return value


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
            value = getattr(self, field.name)
            data = _typed_data(value, field.type)
            if data is not value:
                object.__setattr__(self, field.name, data)
            if not _matches(getattr(self, field.name), field.type):
                raise TypeError(f"invalid gate fact: {field.name}")


@dataclass(frozen=True, slots=True)
class Source(_Record):
    shape: IdentityValue
    position: int | None = None
    digest: IdentityValue | None = None


@dataclass(frozen=True, slots=True)
class Valid(_Record):
    value: IdentityValue
    source: Source


class DerivationFailure(Enum):
    MISSING = auto()
    MALFORMED = auto()
    TRUNCATED = auto()
    UNVERIFIED = auto()
    AMBIGUOUS = auto()
    CONTRADICTORY = auto()
    INAPPLICABLE = auto()


@dataclass(frozen=True, slots=True)
class Failed(_Record):
    code: DerivationFailure
    source: Source
    safe_hint: IdentityValue | None = None


@dataclass(frozen=True, slots=True)
class Derivation(_Record):
    project: Valid | Failed
    namespace: Valid | Failed
    authority: Valid | Failed
    path: Valid | Failed
    item: Valid | Failed
    kind: Valid | Failed
    route: Valid | Failed
    witnesses: tuple[Valid, ...]

    @property
    def complete(self):
        location = (self.namespace,) if isinstance(self.kind, Valid) and self.kind.value == "local" else (
            self.authority, self.path)
        return all(isinstance(field, Valid) for field in (self.project, self.item, self.kind, *location))


@dataclass(frozen=True, slots=True)
class Row(_Record):
    project: ProjectLabel | None
    keys: tuple[IdentityValue, ...]
    namespace: IdentityValue | None = None
    local_id: IdentityValue | None = None
    authority: IdentityValue | None = None
    repo_path: IdentityValue | None = None
    kind: IdentityValue | None = None
    number: int | None = None
    project_verified: bool = False
    path_verified: bool = False
    kind_verified: bool = False
    on_lineage: bool | None = None
    verified_aliases: tuple[ProjectLabel, ...] = ()
    derivation: Derivation | None = None


@dataclass(frozen=True, slots=True)
class Supplied(_Record):
    base: IdentityValue | None = None
    head: IdentityValue | None = None


@dataclass(frozen=True, slots=True)
class Resolved(_Record):
    target: IdentityValue
    tip: IdentityValue | None
    merge_base: IdentityValue | None
    head: IdentityValue | None
    tree: IdentityValue | None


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
    requested: ProjectLabel
    recorded: ProjectLabel


@dataclass(frozen=True, slots=True)
class Identity(_Record):
    relation: SameItem
    reason: Reason | LabelConflict
    verified_candidates: tuple[ProjectLabel, ...] = ()

    def __post_init__(self):
        super(Identity, self).__post_init__()
        if self.verified_candidates and self.reason is not Reason.MISSING_PROJECT:
            raise ValueError("only a missing project carries verified candidates")
        expected = {Reason.VERIFIED: SameItem.SAME, Reason.DIFFERENT: SameItem.DISTINCT}
        if self.relation is not expected.get(self.reason, SameItem.UNRESOLVED):
            raise ValueError("inconsistent identity reason")


@dataclass(frozen=True, slots=True)
class Request(_Record):
    row: Row


@dataclass(frozen=True, slots=True)
class Candidate(_Record):
    row: Row


class IdentityBoundary(Protocol):
    def same_item(self, request: Request, candidate: Candidate) -> Identity: ...


@dataclass(frozen=True, slots=True)
class Comparison(_Record):
    request: Request
    candidate: Candidate

    def resolve(self, boundary: IdentityBoundary) -> Identity:
        return boundary.same_item(self.request, self.candidate)


class ObligationKind(str, Enum):
    CHECK = "check"
    COVERAGE = "coverage"
    FINDING = "finding"


@dataclass(frozen=True, slots=True, order=True)
class Key(_Record):
    kind: ObligationKind
    scope: tuple[IdentityValue, ...]
    origin: tuple[IdentityValue, ...]


@dataclass(frozen=True, slots=True)
class Obligation(_Record):
    key: Key
    authority: IdentityValue
    position: int
    requires: tuple[Key, ...] = ()


@dataclass(frozen=True, slots=True)
class GateEvidence(_Record):
    key: Key
    authority: IdentityValue
    identity: Identity


class Operation(Enum):
    SELECT = auto()
    LAND = auto()


class Fact(Enum):
    HEAD = auto()
    LEDGER = auto()
    TARGET_POLICY = auto()
    COUNT = auto()
    LIMIT = auto()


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
    missing: Fact | None = None

    def __post_init__(self):
        super(Problem, self).__post_init__()
        if self.failure in (GateFailure.MISSING, GateFailure.UNKNOWN) and self.missing is None:
            raise ValueError("identify the missing or unknown input")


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
    attempt: IdentityValue | None = None
    consumed: tuple[IdentityValue, ...] = ()
    obligations: tuple[Obligation, ...] = ()

    @property
    def capped(self) -> bool:
        return self.phase is Phase.CAPPED


Answer = Inapplicable | Problem | Verified | Denied | Stop | Budget


@dataclass(frozen=True, slots=True)
class GateObservation(_Record):
    spend: Spend
    family: IdentityValue
    eligible_families: tuple[IdentityValue, ...]
    findings: tuple[Obligation, ...]
    checkout: str
    remote: str
    coverage: Answer | None
    external: Answer | None
    controlling: tuple[Identity, ...] = ()


@dataclass(frozen=True, slots=True)
class Evaluation(_Record):
    budget: Answer | None
    eligibility: Answer | None
    coverage: Answer | None
    findings: Answer | None
    external: Answer | None
    controlling: tuple[Identity, ...] = ()
    operation: Operation = Operation.LAND

    def __post_init__(self):
        """Leave unknown immutable rule answers to the combiner for a scoped hold."""
        if type(self.operation) is not Operation:
            raise TypeError("unknown operation")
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
    missing: Fact | None = None


@dataclass(frozen=True, slots=True)
class Need(_Record):
    obligation: Obligation


@dataclass(frozen=True, slots=True)
class Continue(_Record):
    """Proceed to the remaining checks."""


Decision = Stop | Denied | GateHold | Need | Continue
