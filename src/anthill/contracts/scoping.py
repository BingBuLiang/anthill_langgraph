"""Structured contracts for a bounded structural investigation."""

from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import Field, JsonValue, RootModel, model_validator

from anthill.contracts.base import StrictModel
from anthill.contracts.claims import ObjectRef
from anthill.contracts.communication import ScopingHandoffPayload, ScopingReportPayload
from anthill.contracts.relations import (
    RELATION_SPECS,
    OpenTopologyRelation,
    TopologyObjectRef,
    EndpointRef,
    UnresolvedEndpoint,
    TopologyRelationType,
    TopologySource,
)
from anthill.contracts.evidence_access import (
    QueryTopologyAction,
    ReadEvidenceAction,
    SearchEvidenceAction,
)
from anthill.contracts.goals import ProposalText
from anthill.contracts.network import ReadScope
from anthill.contracts.relations import RelationOrigin
from anthill.contracts.relations import PremiseStatus as PremiseStatus
from anthill.contracts.relations import RelationPremise as RelationPremise
from anthill.contracts.topology_update import DirectedRemovals


ScopingReturnTrigger = Literal["NO_PROGRESS", "MODEL_BUDGET", "TOOL_CALL_REQUIRED"]


class ScopingGoal(StrictModel):
    mode: Literal["INITIAL_SCOPE", "SCOPE_REVISIT", "SCOPE_PIVOT"] = "SCOPE_REVISIT"
    objective: ProposalText
    known_objects: tuple[ObjectRef, ...] = Field()
    structural_unknowns: tuple[ProposalText, ...] = Field(min_length=1, max_length=8)
    expected_result: ProposalText
    boundary_devices: tuple[ProposalText, ...]
    hypothesis_refs: tuple[ProposalText, ...] = Field(default=(), max_length=4)
    evidence_refs: tuple[ProposalText, ...] = Field(default=(), max_length=16)
    span_refs: tuple[ProposalText, ...] = Field(default=(), max_length=16)
    observation_refs: tuple[ProposalText, ...] = Field(default=(), max_length=16)
    relation_refs: tuple[ProposalText, ...] = Field(default=(), max_length=16)

    @model_validator(mode="after")
    def validate_anchors(self) -> Self:
        if self.mode != "INITIAL_SCOPE" and (
            len(self.known_objects) > 12
        ):
            raise ValueError("At most 12 known objects are supported")
        return self


class ScopingReturnResult(StrictModel):
    """The agent's decision to end the current discovery pass."""

    kind: Literal["RETURN_RESULT"]
    summary: ProposalText | None = None
    sufficiency: Literal["SUFFICIENT", "PARTIAL"] = "PARTIAL"
    use_committed_only: bool = False
    unresolved: tuple[ProposalText, ...] = Field(default=(), max_length=8)
    limitations: tuple[ProposalText, ...] = Field(default=(), max_length=8)


class InitialScopingHandoff(ScopingHandoffPayload):
    kind: Literal["RETURN_RESULT"]


class DirectedScopingReturn(ScopingReportPayload):
    kind: Literal["RETURN_RESULT"]


class ScopingRemoval(DirectedRemovals):
    kind: Literal["REMOVE_TOPOLOGY"]


class ScopingReadNetwork(StrictModel):
    kind: Literal["READ_NETWORK"]
    device: ProposalText
    operation: ProposalText
    scope: ReadScope = ReadScope()
    args: dict[str, JsonValue] = Field(default_factory=dict, max_length=16)
    purpose: ProposalText
    refresh_reason: ProposalText | None = None


class ScopingReadCli(StrictModel):
    kind: Literal["READ_CLI"]
    device: ProposalText
    command: ProposalText
    purpose: ProposalText
    refresh_reason: ProposalText | None = None


class ScopingLoadSkill(StrictModel):
    kind: Literal["LOAD_SKILL"]
    skill_id: ProposalText | None = None
    section: ProposalText | None = None
    query: ProposalText | None = None


class ScopingEvidenceRequest(RootModel[Annotated[
    SearchEvidenceAction | ReadEvidenceAction | QueryTopologyAction,
    Field(discriminator="operation"),
]]):
    @property
    def operation(self) -> str:
        return self.root.operation


class ScopingInspectEvidence(StrictModel):
    kind: Literal["INSPECT_EVIDENCE"]
    request: ScopingEvidenceRequest


class ScopingRawCoverage(StrictModel):
    """Archive coordinates still unread by Scoping, in half-open byte ranges."""

    observation_id: str
    captured_bytes: int
    capture_complete: bool
    unread_ranges: tuple[tuple[int, int], ...]


class ScopingResult(StrictModel):
    """Host-bound snapshot of one investigation and its committed sources."""

    delegation_id: str
    parent_assignment_ref: str | None = None
    goal: ScopingGoal
    outcome: Literal["ANSWERED", "PARTIAL", "BLOCKED"]
    stop_reason: str
    return_trigger: ScopingReturnTrigger | None = None
    case_revision: int
    scope_revision: int
    model_calls: int
    topology_refs: tuple[str, ...] = ()
    physical_reads: int
    evidence_accesses: int
    budget_used: dict[str, int] = Field(default_factory=dict)
    observation_refs: tuple[str, ...] = ()
    scoping_raw_coverage: tuple[ScopingRawCoverage, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    span_refs: tuple[str, ...] = ()
    request_ref: str | None = None
    communication_ref: str | None = Field(default=None, min_length=1)
    local_payload: ScopingHandoffPayload | None = None
    handoff_admission_partial: bool = False

    @model_validator(mode="after")
    def single_cognition_authority(self) -> Self:
        if self.communication_ref is not None and self.local_payload is not None:
            raise ValueError("scoping communication and local cognition are mutually exclusive")
        if self.local_payload is not None and (
            self.goal.mode != "INITIAL_SCOPE"
            or self.stop_reason not in {"RETURN_RESULT", "RETURN_RESULT_ASSISTED"}
        ):
            raise ValueError("local cognition requires an accepted Initial Scoping return")
        if self.handoff_admission_partial and (
            self.goal.mode != "INITIAL_SCOPE"
            or self.communication_ref is None and self.local_payload is None
        ):
            raise ValueError("partial admission requires an accepted Initial Scoping handoff")
        return self


class RelationApplicability(StrEnum):
    CURRENT = "CURRENT"
    SUPERSEDED = "SUPERSEDED"
    STALE = "STALE"
    INVALIDATED = "INVALIDATED"


class RelationComposition(StrictModel):
    kind: Literal["RECIPROCAL_LLDP_REPORTS", "BGP_ROUTE_MAP_PREFIX_LIST_REFERENCE"]
    supporting_relation_refs: tuple[str, ...]
    required_premises: tuple[RelationPremise, ...]
    prefix_list: str | None = None
    route_map_sequence: int | None = None

    unmet_premises: tuple[RelationPremise, ...] = ()

    @model_validator(mode="after")
    def project_unmet_premises(self) -> Self:
        object.__setattr__(self, "unmet_premises", tuple(
            premise for premise in self.required_premises
            if premise.status is not PremiseStatus.SATISFIED
        ))
        return self


class TopologySupport(StrictModel):
    edge_ref: str
    origin: RelationOrigin
    applicability: RelationApplicability
    reasons: tuple[str, ...] = ()
    observation_refs: tuple[str, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    alias_refs: tuple[str, ...] = ()
    declared_source_refs: tuple[str, ...] = ()
    material_refs: tuple[str, ...] = ()
    validation_rule: str | None = None
    validated_fields: tuple[str, ...] = ()


class TopologyEdgeDetail(StrictModel):
    id: str
    relation_type: TopologyRelationType
    open_semantics: OpenTopologyRelation | None = None
    source_object: TopologyObjectRef
    target_object: EndpointRef
    reported_target: UnresolvedEndpoint | None = None
    resolution: Literal["UNRESOLVED", "RESOLVED", "AMBIGUOUS"] | None = None
    basis: Literal["REPORTED", "DECLARED", "DERIVED"] | None = None
    resolves: str | None = None
    binding_refs: tuple[str, ...] = ()
    attributes: dict[str, JsonValue] = Field(default_factory=dict)
    attribute_sources: dict[str, tuple[TopologySource, ...]] = Field(default_factory=dict)
    sources: tuple[TopologySupport, ...]
    omitted_sources: int = 0
    conflicting_relation_refs: tuple[str, ...] = ()
    omitted_conflicts: int = 0
    compositions: tuple[RelationComposition, ...] = ()
    omitted_compositions: int = 0

    @model_validator(mode="after")
    def tagged_semantics(self) -> Self:
        if (self.relation_type == "OPEN") != (self.open_semantics is not None):
            raise ValueError("only OPEN edge details require open semantics")
        return self

    @property
    def directed(self) -> bool:
        return self.open_semantics is not None or RELATION_SPECS[self.relation_type].directed

    @property
    def relation_label(self) -> str:
        if self.open_semantics is not None:
            return f"open:{self.open_semantics.label}"
        return self.relation_type
