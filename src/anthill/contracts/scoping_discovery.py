"""Network discovery proposals and immutable Topology Pool records."""

from typing import Annotated, Literal, Self

from pydantic import Field, JsonValue, model_validator

from anthill.contracts.base import StrictModel
from anthill.contracts.claims import ObjectRef
from anthill.contracts.enums import ObjectType
from anthill.contracts.goals import ProposalText
from anthill.contracts.relations import NetworkRelationType
from anthill.contracts.scopes import ContextNeedProposal

type BasisRefs = Annotated[tuple[ProposalText, ...], Field(min_length=1, max_length=8)]
type ObjectRefs = Annotated[tuple[ProposalText, ...], Field(min_length=1, max_length=8)]
type Modality = Literal["CONFIGURED", "OPERATIONAL", "STRUCTURAL"]
type Derivation = Literal["EXTRACTED", "INFERRED"]
type Polarity = Literal["PRESENT", "EXPLICIT_NEGATION", "NOT_OBSERVED", "SCOPED_ABSENCE"]
type DiscoveryKind = Literal["OBJECT", "ATTRIBUTE", "RELATION", "CANDIDATE", "LEAD", "NEED_ANSWER"]

LOCAL_DISCOVERY_IDENTITIES = (ObjectType.INTERFACE, ObjectType.VLAN, ObjectType.VRRP_INSTANCE)


class DiscoveryBasis(StrictModel):
    basis_refs: BasisRefs
    derivation: Derivation = "INFERRED"
    polarity: Polarity = "PRESENT"
    coverage_domain: ProposalText | None = None
    revises: ProposalText | None = None
    revision_reason: ProposalText | None = None
    withdraw: bool = False

    @model_validator(mode="after")
    def revision_has_reason(self) -> Self:
        if bool(self.revises) != bool(self.revision_reason) or (self.withdraw and not self.revises):
            raise ValueError("Supply revises and revision_reason together for a revision or withdrawal.")
        return self


class DiscoveryAttribute(DiscoveryBasis):
    basis_refs: BasisRefs | None = None
    derivation: Derivation = "EXTRACTED"
    name: ProposalText
    value: JsonValue
    modality: Modality


class DiscoveryObject(ObjectRef):
    ref: ProposalText | None = Field(
        default=None,
        description=(
            "Optional alias declared in this update, e.g. o1. Start with a letter "
            "and use letters, digits, underscores or hyphens."
        ),
    )
    basis_refs: BasisRefs
    attributes: tuple[DiscoveryAttribute, ...] = Field(default=(), max_length=12)


class DiscoveryRelation(DiscoveryBasis):
    ref: ProposalText | None = None
    source: ProposalText
    target: ProposalText
    relation_type: NetworkRelationType
    modality: Modality = "STRUCTURAL"


class DiscoveryCandidate(DiscoveryBasis):
    ref: ProposalText | None = None
    statement: ProposalText = Field(max_length=600)
    object_refs: ObjectRefs
    uncertainty: ProposalText | None = Field(default=None, max_length=400)


class DiscoveryLead(DiscoveryBasis):
    basis_refs: BasisRefs | None = None
    ref: ProposalText | None = None
    statement: ProposalText = Field(max_length=600)
    object_refs: ObjectRefs | None = None
    discovery_refs: tuple[ProposalText, ...] = Field(default=(), max_length=8)


class DiscoveryNeedAnswer(StrictModel):
    need_ref: ProposalText
    answer: ProposalText = Field(max_length=600)
    discovery_refs: ObjectRefs
    completeness: Literal["PARTIAL", "ANSWERED"] = "PARTIAL"


class DiscoveryNeedProposal(ContextNeedProposal):
    purpose: str = Field(default="Guide investigation of the reported symptom.", min_length=1)
    related_symptom_indices: tuple[int, ...] = ()
    ref: ProposalText | None = None
    object_refs: tuple[ProposalText, ...] = Field(default=(), max_length=8)


class DiscoveryUpdate(StrictModel):
    objects: tuple[DiscoveryObject, ...] = Field(default=(), max_length=12)
    relations: tuple[DiscoveryRelation, ...] = Field(default=(), max_length=12)
    candidates: tuple[DiscoveryCandidate, ...] = Field(default=(), max_length=8)
    leads: tuple[DiscoveryLead, ...] = Field(default=(), max_length=8)
    context_need_updates: tuple[DiscoveryNeedProposal | DiscoveryNeedAnswer, ...] = Field(
        default=(), max_length=8
    )


class DiscoverySource(StrictModel):
    ref: str
    observation_refs: tuple[str, ...]
    digest: str | None = None
    blob_digest: str | None = None
    byte_range: tuple[int, int] | None = None
    stream: Literal["stdout"] | None = None
    delivered_ranges: tuple[tuple[int, int], ...] = ()


class DiscoveryRecord(StrictModel):
    """One version of an Agent assertion. All records have exploratory authority."""

    ref: str
    kind: DiscoveryKind
    object_refs: tuple[str, ...] = ()
    objects: tuple[ObjectRef, ...] = ()
    content: dict[str, JsonValue] = Field(default_factory=dict)
    sources: tuple[DiscoverySource, ...]
    config_epoch: str | None
    state_epoch: str | None
    revision: int
    delegation_id: str
    revises: str | None = None
    withdrawn: bool = False
    provenance: Literal["AGENT_PROPOSED"]
    authority: Literal["EXPLORATORY"]
