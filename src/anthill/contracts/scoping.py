"""Structured contracts for a bounded structural investigation."""

from enum import StrEnum
from typing import Literal, Self

from pydantic import Field, JsonValue, model_validator

from anthill.contracts.base import StrictModel
from anthill.contracts.relations import (
    RELATION_SPECS,
    OpenTopologyRelation,
    TopologyObjectRef,
    EndpointRef,
    UnresolvedEndpoint,
    TopologyRelationType,
    TopologySource,
)
from anthill.contracts.relations import RelationOrigin
from anthill.contracts.relations import PremiseStatus as PremiseStatus
from anthill.contracts.relations import RelationPremise as RelationPremise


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
