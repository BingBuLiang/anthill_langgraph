"""Targets and bounded structural path summaries for Case investigation."""

from enum import StrEnum
from ipaddress import ip_address
from typing import Literal, Self

from pydantic import Field, model_validator
from pydantic_core import PydanticCustomError

from anthill.contracts.base import StrictModel
from anthill.contracts.claims import ObjectRef
from anthill.contracts.enums import ObjectType
from anthill.contracts.relations import RelationOrigin, RelationPremise, RouteNextHopRef, UnresolvedRef


class PathKind(StrEnum):
    STRUCTURAL = "STRUCTURAL"
    ROUTE_CANDIDATE = "ROUTE_CANDIDATE"
    DATA_DERIVED = "DATA_DERIVED"
    DATA_OBSERVED = "DATA_OBSERVED"


class PathQuery(StrictModel):
    kind: PathKind
    start: ObjectRef
    target: ObjectRef | None = None
    destination: str | None = Field(default=None, max_length=80)
    routing_context: str | None = Field(default=None, min_length=1, max_length=160)
    target_prefix_list: str | None = Field(default=None, min_length=1, max_length=120)
    policy_stage: Literal["bgp_import", "bgp_export"] | None = None
    max_hops: int = Field(default=4, ge=1, le=6)
    max_paths: int = Field(default=3, ge=1, le=5)

    @model_validator(mode="after")
    def validate_endpoints(self) -> Self:
        if self.kind is PathKind.ROUTE_CANDIDATE:
            if (
                not self.destination or not self.routing_context or self.target
                or self.target_prefix_list or self.policy_stage
                or self.start.object_type not in {ObjectType.DEVICE, ObjectType.INTERFACE}
            ):
                raise ValueError("ROUTE_CANDIDATE needs the observing device/interface, destination and exact routing_context")
            object.__setattr__(self, "destination", str(ip_address(self.destination)))
            return self
        if self.destination or self.routing_context:
            raise ValueError("destination and routing_context apply only to ROUTE_CANDIDATE")
        if self.kind is not PathKind.STRUCTURAL:
            if self.target_prefix_list or self.policy_stage:
                raise ValueError("BGP policy selectors belong to STRUCTURAL")
            return self
        if (self.target is None) == (self.target_prefix_list is None):
            raise PydanticCustomError(
                "scoping_path_target_exclusive",
                "Provide either target or target_prefix_list (not both).",
                {"field": "target"},
            )
        if self.target == self.start:
            raise PydanticCustomError(
                "scoping_path_distinct_endpoints",
                "Path start and target endpoints must be distinct.",
                {"field": "target"},
            )
        return self


    @property
    def is_config_dependency(self) -> bool:
        return self.kind is PathKind.STRUCTURAL and bool(
            self.target_prefix_list or self.policy_stage or any(
                endpoint.object_type in {ObjectType.BGP_PEER, ObjectType.ROUTING_POLICY}
                for endpoint in (self.start, self.target) if endpoint is not None
            )
        )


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
    observation_refs: tuple[str, ...] = ()


class PathHop(StrictModel):
    start: ObjectRef
    end: ObjectRef | None = None
    prefix_list: str | None = None
    route_map_sequence: int | None = None
    relation_type: str
    edge_refs: tuple[str, ...]
    material_refs: tuple[str, ...] = ()
    original_source: ObjectRef
    original_target: ObjectRef | UnresolvedRef
    direction: Literal["FORWARD", "INVERSE_QUERY", "LOCAL_COMPOSITION"]
    origin: RelationOrigin
    applicability: Literal["CURRENT"] = "CURRENT"
    corroborated: bool = False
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


class RouteCandidate(StrictModel):
    report_ref: str
    report: RouteNextHopRef
    resolution: Literal["UNRESOLVED", "RESOLVED", "AMBIGUOUS"]
    resolved_endpoint: ObjectRef | None = None
    binding_refs: tuple[str, ...] = ()
    observation_refs: tuple[str, ...] = ()


class RelatedRouteSegment(StrictModel):
    """A local RIB report on an independently identified adjacent observer.

    The binding identifies the interface, not the routing instance used on
    ingress. This view never asserts a continuation or a selected route.
    """

    after_report_ref: str
    ingress_endpoint: ObjectRef
    ingress_binding_refs: tuple[str, ...]
    continuity: Literal["LOOKUP_CONTEXT_UNVERIFIED"]
    candidate: RouteCandidate


class PathResult(StrictModel):
    query: PathQuery
    paths: tuple[StructuralPath, ...] = ()
    route_candidates: tuple[RouteCandidate, ...] = ()
    related_route_segments: tuple[RelatedRouteSegment, ...] = ()
    gaps: tuple[PathGap, ...] = ()
    completeness: Literal["COMPLETE", "PARTIAL", "UNKNOWN"] = "UNKNOWN"
    operational_status: Literal["UNVERIFIED"] = "UNVERIFIED"
    states_examined: int = 0
    omitted_gaps: int = 0
    search_limited: bool = False
    case_revision: int | None = None
