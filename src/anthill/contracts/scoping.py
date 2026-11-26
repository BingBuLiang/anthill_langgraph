"""Structured contracts for a bounded structural investigation."""

from typing import Literal, Self

from pydantic import Field, model_validator

from anthill.contracts.base import StrictModel
from anthill.contracts.claims import ObjectRef
from anthill.contracts.diagnosis import DiagnosisReadProposal
from anthill.contracts.evidence_access import EvidenceAction
from anthill.contracts.goals import ProposalText
from anthill.contracts.relations import NetworkRelation


class ScopingGoal(StrictModel):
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
    interpretation: ProposalText = Field(max_length=600)
    conditions: tuple[ProposalText, ...] = Field(min_length=1, max_length=6)
    evidence_refs: tuple[ProposalText, ...] = Field(default=(), max_length=8)
    span_refs: tuple[ProposalText, ...] = Field(default=(), max_length=8)

    @model_validator(mode="after")
    def require_support(self) -> Self:
        if not (self.evidence_refs or self.span_refs):
            raise ValueError("a structural candidate requires evidence or retained spans")
        if self.source_object == self.target_object:
            raise ValueError("a structural candidate requires two distinct endpoints")
        return self


class ScopingFindings(StrictModel):
    summary: ProposalText = Field(max_length=1000)
    relation_refs: tuple[ProposalText, ...] = Field(default=(), max_length=16)
    evidence_refs: tuple[ProposalText, ...] = Field(default=(), max_length=16)
    span_refs: tuple[ProposalText, ...] = Field(default=(), max_length=16)
    observation_refs: tuple[ProposalText, ...] = Field(default=(), max_length=16)
    candidates: tuple[StructuralCandidate, ...] = Field(default=(), max_length=6)
    answered: bool = False
    unresolved: tuple[ProposalText, ...] = Field(max_length=8)
    limitations: tuple[ProposalText, ...] = Field(default=(), max_length=8)
    suggested_next_steps: tuple[ProposalText, ...] = Field(default=(), max_length=8)

    @model_validator(mode="after")
    def require_answer_or_unknown(self) -> Self:
        if self.answered and (self.unresolved or not self.relation_refs):
            raise ValueError(
                "an answered goal needs committed relations and no unresolved questions"
            )
        if not (self.relation_refs or self.unresolved):
            raise ValueError("report committed structural relations or retain unresolved questions")
        return self


class ScopingTurn(StrictModel):
    read_network: DiagnosisReadProposal | None = None
    inspect_evidence: EvidenceAction | None = None
    return_result: ScopingFindings | None = None

    @model_validator(mode="after")
    def exactly_one_action(self) -> Self:
        if sum(action is not None for action in (
            self.read_network, self.inspect_evidence, self.return_result,
        )) != 1:
            raise ValueError("Scoping requires exactly one investigation action")
        return self


class ScopingResult(StrictModel):
    """Host-bound snapshot of one investigation and its committed sources."""

    delegation_id: str
    goal: ScopingGoal
    outcome: Literal["ANSWERED", "PARTIAL", "BLOCKED"]
    stop_reason: str
    case_revision: int
    scope_revision: int
    network_revision: int
    model_calls: int
    physical_reads: int
    evidence_accesses: int
    budget_used: dict[str, int] = Field(default_factory=dict)
    observation_refs: tuple[str, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    span_refs: tuple[str, ...] = ()
    relations: tuple[NetworkRelation, ...] = ()
    discovered_objects: tuple[ObjectRef, ...] = ()
    omitted_relations: int = 0
    findings: ScopingFindings | None = None
    unresolved: tuple[str, ...] = ()
    limitations: tuple[str, ...] = ()
