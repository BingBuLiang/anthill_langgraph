from enum import StrEnum
from typing import Annotated, Literal

from pydantic import Field

from anthill.contracts.base import StrictModel
from anthill.evidence.observations import VersionAnchor
from anthill.evidence.pool import EvidenceSpan
from anthill.reasoning.records import BoundRef, Text

HypothesisRef = Annotated[Text, Field(json_schema_extra={"pattern": "^hyp:"})]
FaultKind = Literal["MISSING", "INCORRECT", "EXTRANEOUS", "OPERATIONAL"]
DiagnosisRef = Annotated[
    Text, Field(pattern=r"^(?:E[1-9][0-9]*$|claim:.+@[1-9][0-9]*$)")
]


class DiagnosisDecision(StrEnum):
    """诊断提议，须经 Host 校验才能提交。"""

    CONCLUDE = "CONCLUDE"
    """提议结案（需经过 Host Gate 审核确认，不能等同于 CaseStatus.COMPLETED）。"""

    ABSTAIN = "ABSTAIN"

    PARTIAL = "PARTIAL"


class FaultLocation(StrictModel):
    """Agent-selected location grounded in lawful sources, not a CLI descriptor."""

    device: Text | None = Field(default=None, description="Omit only if the cited sources identify one device.")
    object: Text = Field(description="Name the affected object, config property or operational state in your words.")
    fault_kind: FaultKind
    references: tuple[DiagnosisRef, ...] = Field(
        min_length=1, max_length=64,
        description="Cite delivered evidence, exact stdout spans, or exact-version grounded Claims.",
    )


class TaskOutputSelection(StrictModel):
    """Agent-chosen task scoring fields for one Result location."""

    location_index: int = Field(
        default=0, ge=0, strict=True, description="Zero-based. Required for multiple locations."
    )
    destination: Text | None = None
    fault_port: Text | None = None
    fault_reason: Text | None = None


class SourceBinding(StrictModel):
    """Authenticated source identity used by the Result's location, basis, or reports."""

    operation: str
    version: VersionAnchor
    span: EvidenceSpan
    citation_receipt_ids: tuple[str, ...] = ()
    citation_actors: tuple[str, ...] = ()
    claims: tuple[BoundRef, ...] = ()


class ResultBasisBinding(StrictModel):
    """Index an adopted reference into the Result's unique source bindings."""

    reference: str
    claims: tuple[BoundRef, ...] = ()
    source_refs: tuple[str, ...]


class SymptomContribution(StrictModel):
    symptom: Text = Field(description="Exact symptom_id from the Task.")
    explanation: Text


ResultID = Annotated[str, Field(pattern=r"^R[1-9][0-9]*$")]


class RCAResult(StrictModel):
    """One saved judgment. Mechanisms and reports use exact target@version keys."""

    result_id: ResultID
    decision: DiagnosisDecision
    summary: Text
    mechanisms: dict[str, str] = Field(default_factory=dict)
    reports: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    locations: tuple[FaultLocation, ...] = ()
    output_selections: tuple[TaskOutputSelection, ...] = ()
    contributions: tuple[SymptomContribution, ...] = ()
    alternatives: tuple[str, ...] = ()
    topology_dependencies: tuple[BoundRef, ...] = ()
    relation_refs: tuple[str, ...] = ()
    basis_bindings: tuple[ResultBasisBinding, ...] = ()
    limitations: tuple[Text, ...] = ()
    unresolved: tuple[Text, ...] = ()
    follow_up: Text | None = None


class DiagnosisResult(StrictModel):
    """An ordered selection with one immutable archive binding per cited span."""

    case_id: str
    case_revision: int = Field(ge=1)
    results: tuple[RCAResult, ...] = Field(min_length=1)
    source_bindings: dict[str, SourceBinding] = Field(default_factory=dict)
    config_epoch: str | None = None

    @property
    def evidence_ids(self) -> tuple[str, ...]:
        return tuple(sorted(self.source_bindings))

    @property
    def decision(self) -> DiagnosisDecision:
        if any(row.decision == DiagnosisDecision.PARTIAL for row in self.results):
            return DiagnosisDecision.PARTIAL
        return self.results[0].decision

    @property
    def diagnostic_decision(self) -> Literal["complete", "partial", "abstain"]:
        return {DiagnosisDecision.CONCLUDE: "complete", DiagnosisDecision.PARTIAL: "partial",
                DiagnosisDecision.ABSTAIN: "abstain"}[self.decision]
