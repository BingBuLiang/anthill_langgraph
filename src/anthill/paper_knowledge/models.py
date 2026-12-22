"""Typed producer contracts. Values must be projected from trusted Host state."""

from dataclasses import dataclass
from enum import StrEnum


class Role(StrEnum):
    GDA = "gda"
    HVA = "hva"


class Truth(StrEnum):
    ACTIVE = "active"
    SUPPORTED = "supported"
    REFUTED = "refuted"
    UNKNOWN = "unknown"


class ObservationState(StrEnum):
    OBSERVED = "observed"
    OBTAINABLE = "obtainable"
    UNAVAILABLE = "unavailable"


class Gap(StrEnum):
    COVERAGE = "coverage"
    DISCRIMINATION = "discrimination"
    VALIDATION = "validation"
    CHALLENGE = "challenge"
    EXPLORATION = "exploration"


class Outcome(StrEnum):
    SUPPORT = "support"
    REFUTE = "refute"
    BOTH = "both"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Observation:
    object_id: str
    fingerprint: str
    observable: str


@dataclass(frozen=True)
class Hypothesis:
    ref: str
    status: Truth
    predicted: tuple[str, ...] = ()
    mechanism: str = ""


@dataclass(frozen=True)
class Check:
    object_id: str
    capability: str
    argument: str


@dataclass(frozen=True)
class Snapshot:
    case_id: str
    role: Role
    revision: str
    query: str
    assignment: str = ""
    subject: str = ""
    object_id: str = ""
    observations: tuple[Observation, ...] = ()
    hypotheses: tuple[Hypothesis, ...] = ()
    authorized_checks: tuple[Check, ...] = ()
    completed_checks: tuple[Check, ...] = ()
    uncovered: tuple[str, ...] = ()
    conflicting: bool = False
    validation_pending: bool = True
    closing: bool = False
    actor: str = ""

    @property
    def scope(self) -> tuple[str, str, str, str, str]:
        return (self.case_id, str(self.role), self.actor, self.assignment, self.subject)

    def valid(self) -> bool:
        return bool(
            self.case_id
            and self.revision
            and self.role in (Role.GDA, Role.HVA)
            and (self.role != Role.HVA or (self.assignment and self.subject))
            and (self.role != Role.GDA or (not self.assignment and not self.subject))
        )

    @property
    def live(self) -> tuple[Hypothesis, ...]:
        return tuple(h for h in self.hypotheses if h.status != Truth.REFUTED)


@dataclass(frozen=True)
class Source:
    document: str
    passage: int
    digest: str
    page: int
    block: int


@dataclass(frozen=True)
class Advice:
    scope: tuple[str, str, str, str, str]
    revision: str
    method_id: str
    source: Source
    check: Check
    gap: Gap
    text: str
    authority: str = "advisory_only"
    evidence_key: tuple = ()

    def wire(self) -> dict:
        # Scope identifiers remain private to Host, not model evidence.
        return {
            "authority": self.authority,
            "method": self.method_id,
            "source": {
                "document": self.source.document,
                "passage": self.source.passage,
                "page": self.source.page,
                "block": self.source.block,
                "digest": self.source.digest,
            },
            "guidance": self.text,
        }

    @property
    def key(self) -> tuple:
        # Dedup across revisions for the same check and method. New evidence may
        # cause a different check, but may not re-send an identical packet.
        return (self.scope, self.method_id, self.check, self.evidence_key)
