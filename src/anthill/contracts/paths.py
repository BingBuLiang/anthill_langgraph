"""Targets and bounded structural path summaries for Case investigation."""

from enum import StrEnum
from typing import Literal, Self

from pydantic import Field, model_validator
from pydantic_core import PydanticCustomError

from anthill.contracts.base import StrictModel
from anthill.contracts.claims import ObjectRef
from anthill.contracts.relations import RelationOrigin, RelationPremise


class PathKind(StrEnum):
    TOPOLOGICAL = "TOPOLOGICAL"
    CONFIGURATION_DEPENDENCY = "CONFIGURATION_DEPENDENCY"
    BEHAVIOR_CANDIDATE = "BEHAVIOR_CANDIDATE"


class PathGoal(StrictModel):
    kind: PathKind
    start: ObjectRef
    target: ObjectRef | None = None
    target_prefix_list: str | None = Field(default=None, min_length=1, max_length=120)
    policy_stage: Literal["bgp_import", "bgp_export"] | None = None
    investigation_topic: str | None = Field(default=None, max_length=160)
    max_hops: int = Field(default=4, ge=1, le=6)
    max_paths: int = Field(default=3, ge=1, le=5)

    @model_validator(mode="after")
    def validate_endpoints(self) -> Self:
        if (self.target is None) == (self.target_prefix_list is None):
            raise PydanticCustomError(
                "scoping_path_target_exclusive",
                "Provide either target or target_prefix_list (not both).",
                {"field": "target"},
            )
        if self.target_prefix_list and self.kind is not PathKind.CONFIGURATION_DEPENDENCY:
            raise PydanticCustomError(
                "scoping_path_prefix_list_kind",
                "target_prefix_list requires kind=CONFIGURATION_DEPENDENCY.",
                {"field": "kind"},
            )
        if self.policy_stage and self.kind is not PathKind.CONFIGURATION_DEPENDENCY:
            raise PydanticCustomError(
                "scoping_path_policy_stage_kind",
                "policy_stage requires kind=CONFIGURATION_DEPENDENCY.",
                {"field": "policy_stage"},
            )
        if self.target == self.start:
            raise PydanticCustomError(
                "scoping_path_distinct_endpoints",
                "Path start and target endpoints must be distinct.",
                {"field": "target"},
            )
        return self


class PathGap(StrictModel):
    reason: Literal[
        "IDENTITY_GAP",
        "RELATION_GAP",
        "EVIDENCE_GAP",
        "APPLICABILITY_GAP",
        "CONFLICT_GAP",
        "CAPABILITY_GAP",
        "SEARCH_LIMIT_REACHED",
        "DEADLINE_EXCEEDED",
    ]
    frontier: ObjectRef
    detail: str
    relation_refs: tuple[str, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    finding_refs: tuple[str, ...] = ()
    observation_refs: tuple[str, ...] = ()


class PathHop(StrictModel):
    start: ObjectRef
    end: ObjectRef | None = None
    prefix_list: str | None = None
    route_map_sequence: int | None = None
    relation_type: str
    record_refs: tuple[str, ...]
    original_source: ObjectRef
    original_target: ObjectRef
    direction: Literal["FORWARD", "INVERSE_QUERY", "LOCAL_COMPOSITION"]
    origin: RelationOrigin
    applicability: Literal["CURRENT"] = "CURRENT"
    corroborated: bool = False
    candidate_disposition: Literal["UNVERIFIED", "CONFIRMED"] | None = None
    candidate_conditions: tuple[str, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    span_refs: tuple[str, ...] = ()
    observation_refs: tuple[str, ...] = ()
    alias_refs: tuple[str, ...] = ()
    required_premises: tuple[RelationPremise, ...] = ()
    corroboration_premises: tuple[RelationPremise, ...] = ()


class StructuralPath(StrictModel):
    hops: tuple[PathHop, ...]
    reaches_target: bool
    completeness: Literal["COMPLETE", "PARTIAL"]
    joint_applicability: Literal["APPLICABLE", "UNKNOWN", "NOT_APPLICABLE"]
    root_observation_count: int


class PathResult(StrictModel):
    goal: PathGoal
    paths: tuple[StructuralPath, ...] = ()
    gaps: tuple[PathGap, ...] = ()
    completeness: Literal["COMPLETE", "PARTIAL", "UNKNOWN"] = "UNKNOWN"
    operational_status: Literal["UNVERIFIED"] = "UNVERIFIED"
    states_examined: int = 0
    omitted_gaps: int = 0
    search_limited: bool = False
    case_revision: int | None = None
    delegation_id: str | None = None
