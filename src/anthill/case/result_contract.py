from enum import StrEnum
from typing import Annotated, Literal

from pydantic import Field

from anthill.contracts.base import StrictModel
from anthill.evidence.excerpts import EvidenceSpan
from anthill.evidence.records import ConfigPath, VersionAnchor
from anthill.evidence.status import EvidenceOrigin
from anthill.reasoning.records import BoundRef, Text

HypothesisRef = Annotated[Text, Field(json_schema_extra={"pattern": "^hyp:"})]
FaultKind = Literal["MISSING", "INCORRECT", "EXTRANEOUS", "OPERATIONAL"]
DiagnosisRef = Annotated[
    Text, Field(pattern=r"^(?:E[1-9][0-9]*$|ev:.+|span:.+|claim:.+@[1-9][0-9]*$)")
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

    evidence_id: str
    observation_id: str
    subject_key: str
    origin: EvidenceOrigin
    operation: str
    version: VersionAnchor
    config_path: ConfigPath | None = None
    source_config_digest: str | None = None
    stdout_digest: str | None = None
    span: EvidenceSpan | None = None
    citation_receipt_ids: tuple[str, ...] = ()
    citation_actors: tuple[str, ...] = ()
    claims: tuple[BoundRef, ...] = ()


class DiagnosisBasisBinding(StrictModel):
    """Resolved provenance during admission, before unique sources are frozen."""

    reference: str
    claims: tuple[BoundRef, ...] = ()
    sources: tuple[SourceBinding, ...]


class ResultBasisBinding(StrictModel):
    """Index an adopted reference into the Result's unique source bindings."""

    reference: str
    claims: tuple[BoundRef, ...] = ()
    source_refs: tuple[str, ...]


class SymptomContribution(StrictModel):
    symptom: Text = Field(description="Exact symptom_id from the Task.")
    explanation: Text


class SymptomExplanation(SymptomContribution):
    hypotheses: tuple[HypothesisRef, ...] = Field(
        min_length=1,
        max_length=16,
        description="Selected exact mechanism versions explaining this symptom.",
    )


class DiagnosisDecisionProposal(StrictModel):
    """A version-bound diagnosis proposal for Case result admission."""

    decision: DiagnosisDecision
    case_revision: int = Field(ge=0)
    evidence_version: Text
    selected_hypotheses: tuple[Text, ...] = ()
    report_refs: tuple[Text, ...] = ()
    locations: tuple[FaultLocation, ...] = ()
    output_selections: tuple[TaskOutputSelection, ...] = ()
    locations_by_target: dict[str, tuple[int, ...]] = {}
    explained_symptoms: tuple[Text, ...] = ()
    relation_refs: tuple[Text, ...] = ()
    alternative_hypotheses: tuple[BoundRef, ...] = ()
    follow_up: Text | None = None
    summary: Text | None = None
    basis: tuple[Text, ...] = ()
    unresolved: tuple[Text, ...] = ()
    limitations: tuple[Text, ...] = ()
    symptom_explanations: tuple[SymptomExplanation, ...] = ()
    hypothesis_bindings: tuple[BoundRef, ...] = ()
    reports_by_target: dict[str, tuple[str, ...]] = {}
