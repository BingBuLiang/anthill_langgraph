"""Audit contracts for one diagnostic execution trace."""

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Literal

from anthill.contracts.evidence import EvidenceRef


class Activity(StrEnum):
    PLAN = "PLAN"
    EXPLORE = "EXPLORE"
    HYPOTHESIZE = "HYPOTHESIZE"
    ANALYZE = "ANALYZE"
    VERIFY = "VERIFY"
    OBSERVE = "OBSERVE"
    REFLECT = "REFLECT"
    RECOVER = "RECOVER"
    TERMINATE = "TERMINATE"


class Epistemic(StrEnum):
    PROPOSED = "PROPOSED"
    SUPPORTED = "SUPPORTED"
    VERIFIED = "VERIFIED"
    REFUTED = "REFUTED"
    CONDITIONAL = "CONDITIONAL"
    UNKNOWN = "UNKNOWN"
    STALE = "STALE"


class Outcome(StrEnum):
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"
    PARTIAL = "PARTIAL"
    BLOCKED = "BLOCKED"
    NO_PROGRESS = "NO_PROGRESS"
    SKIPPED = "SKIPPED"
    ABORTED = "ABORTED"


class FailureRole(StrEnum):
    ERROR_ORIGIN = "ERROR_ORIGIN"
    ERROR_CARRIER = "ERROR_CARRIER"
    ERROR_TRANSFORM = "ERROR_TRANSFORM"
    ERROR_CORRECTED = "ERROR_CORRECTED"
    FAILURE_SYMPTOM = "FAILURE_SYMPTOM"
    BARRIER_FAILURE = "BARRIER_FAILURE"


class Operation(StrEnum):
    ACQUIRE_EVIDENCE = "ACQUIRE_EVIDENCE"
    ASSESS_ROOT_CAUSE = "ASSESS_ROOT_CAUSE"
    CHECK_DIAGNOSIS_READY = "CHECK_DIAGNOSIS_READY"


class ClaimType(StrEnum):
    HYPOTHESIS = "HYPOTHESIS"
    FACT = "FACT"
    INTERMEDIATE = "INTERMEDIATE"


class Relation(StrEnum):
    DEPENDS_ON = "DEPENDS_ON"
    SUPPORTED_BY = "SUPPORTED_BY"
    CONTRADICTED_BY = "CONTRADICTED_BY"
    DERIVED_FROM = "DERIVED_FROM"


class NodeType(StrEnum):
    CLAIM = "CLAIM"
    EVIDENCE = "EVIDENCE"
    EVENT = "EVENT"


@dataclass(frozen=True, slots=True)
class NodeRef:
    kind: NodeType
    id: str


@dataclass(frozen=True, slots=True)
class DependencyEdge:
    source: NodeRef
    target: NodeRef
    relation: Relation


@dataclass(frozen=True, slots=True)
class Claim:
    claim_id: str
    case_id: str
    task_id: str
    claim_type: ClaimType
    proposition: str
    status: Epistemic
    source_event_id: str
    evidence_refs: tuple[str, ...]
    assumption_refs: tuple[str, ...]
    config_epoch: str
    state_epoch: int
    created_at: str
    updated_at: str
    structured_predicate: str | None = None


@dataclass(frozen=True, slots=True)
class TraceScope:
    case_id: str
    task_id: str
    agent_instance_id: str
    trace_id: str
    config_epoch: str


@dataclass(frozen=True, slots=True)
class ClaimDeclaration:
    claim_id: str
    claim_type: ClaimType
    proposition: str


@dataclass(frozen=True, slots=True)
class ClaimAssessment:
    claim_id: str
    status: Epistemic


@dataclass(frozen=True, slots=True)
class ReasoningEvent:
    event_id: str
    scope: TraceScope
    span_id: str
    parent_span_id: str | None
    sequence: int
    timestamp: str
    activity: Activity
    operation: Operation | None
    outcome: Outcome
    decision_summary: str
    input_refs: tuple[NodeRef, ...] = ()
    output_refs: tuple[NodeRef, ...] = ()
    state_epoch: int = 0
    metadata: tuple[tuple[str, str], ...] = ()
    epistemic: Epistemic | None = None
    failure_role: FailureRole | None = None
    origin: Literal["runtime", "agent"] = "runtime"
    declarations: tuple[ClaimDeclaration, ...] = ()
    assessments: tuple[ClaimAssessment, ...] = ()
    evidence: tuple[EvidenceRef, ...] = ()
    edges: tuple[DependencyEdge, ...] = ()


@dataclass(slots=True)
class ReasoningState:
    scope: TraceScope
    state_epoch: int = 0
    claims: dict[str, Claim] = field(default_factory=dict)
    evidence: dict[str, EvidenceRef] = field(default_factory=dict)
    edges: list[DependencyEdge] = field(default_factory=list)
    evidence_bindings: dict[DependencyEdge, tuple[int, int]] = field(default_factory=dict)
    events: list[ReasoningEvent] = field(default_factory=list)

    @property
    def active_hypotheses(self) -> tuple[Claim, ...]:
        return tuple(claim for claim in self.unresolved if claim.claim_type is ClaimType.HYPOTHESIS)

    @property
    def supported(self) -> tuple[Claim, ...]:
        return self._with_status(Epistemic.SUPPORTED, Epistemic.VERIFIED)

    @property
    def refuted(self) -> tuple[Claim, ...]:
        return self._with_status(Epistemic.REFUTED)

    @property
    def unresolved(self) -> tuple[Claim, ...]:
        return self._with_status(
            Epistemic.PROPOSED,
            Epistemic.SUPPORTED,
            Epistemic.CONDITIONAL,
            Epistemic.UNKNOWN,
            Epistemic.STALE,
        )

    @property
    def recent_events(self) -> tuple[ReasoningEvent, ...]:
        return tuple(self.events[-20:])

    def _with_status(self, *statuses: Epistemic) -> tuple[Claim, ...]:
        return tuple(claim for claim in self.claims.values() if claim.status in statuses)
