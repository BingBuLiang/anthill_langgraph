"""Structured contracts for a bounded structural investigation."""

from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import Field, JsonValue, RootModel, model_validator
from pydantic_core import PydanticCustomError

from anthill.contracts.base import StrictModel
from anthill.contracts.claims import ObjectRef
from anthill.contracts.diagnosis import SkillLoadProposal
from anthill.contracts.evidence import VersionAnchor
from anthill.contracts.evidence_access import (
    InspectMaterialAction,
    ListObservationsAction,
    QueryTopologyAction,
    ReadEvidenceAction,
    RetainEvidenceAction,
    SearchEvidenceAction,
    SelectStructureAction,
)
from anthill.contracts.goals import ProposalText
from anthill.contracts.network import ReadScope
from anthill.contracts.paths import PathGoal, PathResult
from anthill.contracts.relations import NetworkRelation, RelationOrigin
from anthill.contracts.relations import PremiseStatus as PremiseStatus
from anthill.contracts.relations import RelationPremise as RelationPremise
from anthill.contracts.scoping_discovery import DiscoveryUpdate


class ScopingGoal(StrictModel):
    mode: Literal["INITIAL_SCOPE", "SCOPE_REVISIT", "SCOPE_PIVOT"] = "SCOPE_REVISIT"
    path_goal: PathGoal | None = None
    objective: ProposalText = Field(max_length=600)
    known_objects: tuple[ObjectRef, ...] = Field(min_length=1, max_length=12)
    structural_unknowns: tuple[ProposalText, ...] = Field(min_length=1, max_length=8)
    expected_result: ProposalText = Field(max_length=600)
    boundary_devices: tuple[ProposalText, ...] = Field(min_length=1, max_length=12)
    hypothesis_refs: tuple[ProposalText, ...] = Field(default=(), max_length=4)
    evidence_refs: tuple[ProposalText, ...] = Field(default=(), max_length=16)
    span_refs: tuple[ProposalText, ...] = Field(default=(), max_length=16)
    observation_refs: tuple[ProposalText, ...] = Field(default=(), max_length=16)
    relation_refs: tuple[ProposalText, ...] = Field(default=(), max_length=16)


class StructuralCandidate(StrictModel):
    """A source-backed interpretation with explicit conditions and no relation authority."""

    source_object: ObjectRef
    target_object: ObjectRef
    relation_type: ProposalText = Field(default="STRUCTURAL_CANDIDATE", max_length=100)
    revises: ProposalText | None = Field(default=None, max_length=160)
    interpretation: ProposalText = Field(max_length=600)
    conditions: tuple[ProposalText, ...] = Field(min_length=1, max_length=6)
    evidence_refs: tuple[ProposalText, ...] = Field(
        default=(), max_length=8, description="Current delivered Evidence IDs. Supply evidence_refs or span_refs.",
    )
    span_refs: tuple[ProposalText, ...] = Field(
        default=(), max_length=8, description="Current retained stdout span IDs. Supply span_refs or evidence_refs.",
    )

    @model_validator(mode="after")
    def require_support(self) -> Self:
        if not (self.evidence_refs or self.span_refs):
            raise PydanticCustomError(
                "scoping_candidate_sources_required",
                "A structural candidate requires evidence_refs or span_refs.",
            )
        if self.source_object == self.target_object:
            raise PydanticCustomError(
                "scoping_candidate_distinct_endpoints",
                "A structural candidate requires two distinct endpoints.",
            )
        return self


class ScopingReturnResult(StrictModel):
    """The agent's decision to end the current discovery pass."""

    kind: Literal["RETURN_RESULT"]
    summary: ProposalText | None = None
    sufficiency: Literal["SUFFICIENT", "PARTIAL"] = "PARTIAL"
    unresolved: tuple[ProposalText, ...] = Field(default=(), max_length=8)
    limitations: tuple[ProposalText, ...] = Field(default=(), max_length=8)


class ScopingDiscoveryUpdate(DiscoveryUpdate):
    kind: Literal["SUBMIT_DISCOVERY_UPDATE"]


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


class ScopingLoadSkill(SkillLoadProposal):
    kind: Literal["LOAD_SKILL"]


class ScopingEvidenceRequest(RootModel[Annotated[
    ListObservationsAction | SearchEvidenceAction | ReadEvidenceAction | SelectStructureAction
    | RetainEvidenceAction | InspectMaterialAction | QueryTopologyAction,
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
    case_revision: int
    scope_revision: int
    path_result: PathResult | None = None
    network_revision: int
    model_calls: int
    discovery_refs: tuple[str, ...] = ()
    unresolved_need_refs: tuple[str, ...] = ()
    agent_sufficiency: Literal["SUFFICIENT", "PARTIAL"] | None = None
    physical_reads: int
    evidence_accesses: int
    budget_used: dict[str, int] = Field(default_factory=dict)
    observation_refs: tuple[str, ...] = ()
    scoping_raw_coverage: tuple[ScopingRawCoverage, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    span_refs: tuple[str, ...] = ()
    relations: tuple[NetworkRelation, ...] = ()
    discovered_objects: tuple[ObjectRef, ...] = ()
    omitted_relations: int = 0
    omitted_discovered_objects: int = 0
    summary: str | None = None
    candidates: tuple[StructuralCandidate, ...] = ()
    suggested_next_steps: tuple[str, ...] = ()
    unresolved: tuple[str, ...] = ()
    limitations: tuple[str, ...] = ()


def result_candidates(result: ScopingResult) -> tuple[tuple[str, StructuralCandidate], ...]:
    return tuple(
        (f"candidate:{result.delegation_id}:{i}", candidate)
        for i, candidate in enumerate(result.candidates)
    )


class RelationApplicability(StrEnum):
    CURRENT = "CURRENT"
    SUPERSEDED = "SUPERSEDED"
    STALE = "STALE"
    INVALIDATED = "INVALIDATED"


class CandidateDisposition(StrEnum):
    UNVERIFIED = "UNVERIFIED"
    CONFIRMED = "CONFIRMED"
    DISPUTED = "DISPUTED"
    CONTRADICTED = "CONTRADICTED"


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


class RelationSource(StrictModel):
    record_ref: str
    origin: RelationOrigin
    applicability: RelationApplicability
    reasons: tuple[str, ...] = ()
    observation_refs: tuple[str, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    span_refs: tuple[str, ...] = ()
    alias_refs: tuple[str, ...] = ()
    version_anchor: VersionAnchor | None = None
    delegation_id: str | None = None
    case_revision: int | None = None
    disposition: CandidateDisposition | None = None
    authority_refs: tuple[str, ...] = ()
    declared_source_refs: tuple[str, ...] = ()
    required_premises: tuple[RelationPremise, ...] = ()
    omitted_authority_refs: int = 0
    candidate: StructuralCandidate | None = None


class StructuralRelationGroup(StrictModel):
    relation_type: str
    source_object: ObjectRef
    target_object: ObjectRef
    sources: tuple[RelationSource, ...]
    record_count: int
    root_observation_count: int
    current_root_observation_count: int
    historical_count: int
    omitted_adverse_sources: int = 0
    conflicting_relation_refs: tuple[str, ...] = ()
    omitted_conflicts: int = 0
    compositions: tuple[RelationComposition, ...] = ()
    omitted_compositions: int = 0
    selected_authority_refs: tuple[str, ...] = ()
    omitted_selected_authority_refs: int = 0
