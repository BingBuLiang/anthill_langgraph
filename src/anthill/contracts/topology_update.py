"""Agent proposals for an atomic topology and Case metadata update."""

from typing import Annotated, Literal, Self

from pydantic import Field, JsonValue, model_validator

from anthill.contracts.base import StrictModel
from anthill.contracts.claims import ObjectRef
from anthill.contracts.enums import ObjectType
from anthill.contracts.goals import ProposalText
from anthill.contracts.relations import NetworkRelationType
from anthill.contracts.scopes import ContextNeedProposal

type MaterialRefs = Annotated[tuple[ProposalText, ...], Field(max_length=8)]
TOPOLOGY_BASIS = (
    "Use delivered normalized Evidence IDs, stdout source_ref (receipt:), or retained span: IDs. "
    "Match the device and assertion. Bare raw-cli IDs and provenance-only IDs are locators."
)


class TopologyObjectUpdate(StrictModel):
    ref: ProposalText | None = Field(
        default=None, description="Same-update alias matching [A-Za-z][A-Za-z0-9_-]{0,63}.",
    )
    node_ref: ProposalText | None = None
    object_type: ObjectType | None = None
    identity: dict[str, str] = Field(default_factory=dict, max_length=12)
    basis_refs: MaterialRefs = Field(default=(), description="Overrides the shared basis_refs.")
    attributes: dict[str, JsonValue] = Field(default_factory=dict, max_length=12)
    attribute_basis: dict[str, MaterialRefs] = Field(
        default_factory=dict, max_length=12, description="Sources by attribute name.",
    )

    @model_validator(mode="after")
    def select_identity(self) -> Self:
        if self.node_ref is not None:
            if self.object_type is not None or self.identity:
                raise ValueError("Use node_ref or object_type and identity.")
        elif self.object_type is None or not self.identity:
            raise ValueError("Supply object_type and identity for a new object.")
        return self


class TopologyRelationUpdate(StrictModel):
    ref: ProposalText | None = None
    source: ProposalText
    target: ProposalText
    relation_type: NetworkRelationType
    basis_refs: MaterialRefs = Field(default=(), description="Overrides the shared basis_refs.")
    attributes: dict[str, JsonValue] = Field(default_factory=dict, max_length=12)
    attribute_basis: dict[str, MaterialRefs] = Field(
        default_factory=dict, max_length=12, description="Sources by attribute name.",
    )


class TopologyRemoval(StrictModel):
    ref: ProposalText
    reason: ProposalText = Field(max_length=400)
    basis_refs: MaterialRefs
    attribute: ProposalText | None = None


class CaseLeadProposal(StrictModel):
    ref: ProposalText | None = None
    statement: ProposalText = Field(max_length=600)
    object_refs: MaterialRefs = ()
    objects: tuple[ObjectRef, ...] = Field(default=(), max_length=8)
    basis_refs: MaterialRefs = ()


class TopologyNeedProposal(ContextNeedProposal):
    purpose: str = Field(default="Guide investigation of the reported symptom.", min_length=1)
    related_symptom_indices: tuple[int, ...] = ()
    ref: ProposalText | None = None
    object_refs: MaterialRefs = ()


class TopologyNeedAnswer(StrictModel):
    need_ref: ProposalText
    answer: ProposalText = Field(max_length=600)
    topology_refs: MaterialRefs
    completeness: Literal["PARTIAL", "ANSWERED"] = "PARTIAL"


class TopologyUpdate(StrictModel):
    basis_refs: MaterialRefs = ()
    objects: tuple[TopologyObjectUpdate, ...] = Field(default=(), max_length=12)
    relations: tuple[TopologyRelationUpdate, ...] = Field(default=(), max_length=12)
    removals: tuple[TopologyRemoval, ...] = Field(default=(), max_length=8)
    leads: tuple[CaseLeadProposal, ...] = Field(default=(), max_length=8)
    close_leads: MaterialRefs = ()
    context_need_updates: tuple[TopologyNeedProposal | TopologyNeedAnswer, ...] = Field(
        default=(), max_length=8,
    )
