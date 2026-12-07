"""Version-bound L5 proposals and Host-committed diagnosis results."""

from typing import Annotated, Literal

from pydantic import Field, JsonValue, StringConstraints, model_validator
from pydantic_core import PydanticCustomError

from anthill.contracts.base import StrictModel
from anthill.contracts.enums import DiagnosisDecision, EvidenceOrigin
from anthill.contracts.evidence import ConfigPath, VersionAnchor
from anthill.contracts.evidence_access import EvidenceQuote, EvidenceSpan
from anthill.contracts.network import ReadScope

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1600)]


class FaultAnchor(StrictModel):
    """Agent's localization of a specific configuration entry or observed state."""

    hypothesis_ref: Text
    kind: Literal["CONFIGURATION", "NON_CONFIGURATION"] = Field(
        description="CONFIGURATION requires a configuration source from the anchored device. Use NON_CONFIGURATION for an observed-state subject.",
    )
    device: Text
    localization: Text = Field(
        description="Specific configuration object or observed state in operator-facing terms.",
    )
    evidence_ref: Text
    span_ref: Text | EvidenceQuote | None = Field(
        default=None,
        description="A retained stdout span or an exact quote from the anchored observation.",
    )
    contribution: Text
    destination: Text | None = None
    fault_port: Text | None = None
    fault_reason: Text | None = None


class FaultAnchorBinding(StrictModel):
    """Authoritative provenance of a Host-admitted FaultAnchor."""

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


class DecisionBasis(StrictModel):
    """Agent interpretation grounded in current Evidence."""

    rationale: Text
    evidence_refs: tuple[Text, ...] = ()

    @model_validator(mode="after")
    def require_basis(self) -> "DecisionBasis":
        if not self.evidence_refs:
            raise PydanticCustomError(
                "diagnosis_decision_evidence_required",
                "Supply at least one current delivered Evidence ID in evidence_refs.",
                {"field": "evidence_refs"},
            )
        return self


class AlternativeJudgment(DecisionBasis):
    hypothesis_ref: Text
    disposition: Literal["REFUTED", "SAME_RCA", "COEXISTS", "CHANGES_RCA", "UNRESOLVED"]
    anchor_evidence_ref: Text | None = None


class ContradictionJudgment(StrictModel):
    rationale: Text
    finding_refs: tuple[Text, ...] = ()
    evidence_refs: tuple[Text, ...] = ()
    disposition: Literal["SUPERSEDED_BY_REVISION", "NON_DECISIVE", "DECISIVE"]

    @model_validator(mode="after")
    def require_basis(self) -> "ContradictionJudgment":
        if not self.finding_refs and not self.evidence_refs:
            raise PydanticCustomError(
                "diagnosis_contradiction_basis_required",
                "Supply a current Evidence ID in evidence_refs or a current Finding ID in finding_refs.",
                {"field": "evidence_refs"},
            )
        return self


class DiagnosisReadProposal(StrictModel):
    """Model-facing query and purpose. The Host supplies ReadRequest identity."""

    device: Text
    operation: Text
    scope: ReadScope = ReadScope()
    args: dict[str, JsonValue] = Field(default_factory=dict, max_length=16)
    purpose: Text
    refresh_reason: Text | None = None
    hypothesis_refs: tuple[Text, ...] = Field(default=(), max_length=4)
    evidence_refs: tuple[Text, ...] = Field(default=(), max_length=12)


class CliReadProposal(StrictModel):
    """Model-facing general CLI read proposal. The Host supplies ReadRequest identity."""

    device: Text
    command: Text
    purpose: Text
    refresh_reason: Text | None = None
    hypothesis_refs: tuple[Text, ...] = Field(default=(), max_length=4)


class SkillLoadProposal(StrictModel):
    """Model-facing Skill discovery or loading proposal (Stage K1-K3)."""

    skill_id: Text | None = None
    section: Text | None = None
    query: Text | None = None
    purpose: Text | None = None

    @model_validator(mode="after")
    def _require_target(self) -> "SkillLoadProposal":
        if self.skill_id is None and self.query is None:
            raise PydanticCustomError(
                "diagnosis_skill_target_required", "SkillLoadProposal requires skill_id or query",
            )
        return self


class CandidateInterpretation(StrictModel):
    """Agent's evidence-grounded candidate interpretation of raw observations (SDO-P3).

    Never constitutes a deterministic Fact, EvidenceRecord, or VerificationFinding.
    """

    ref: Text = Field(max_length=64)
    kind: Literal["DIRECT_READING", "COMBINATION_INFERENCE"] = "DIRECT_READING"
    claim_text: Text
    target_objects: tuple[Text, ...] = Field(default=(), max_length=6)
    span_refs: tuple[Text, ...] = Field(
        default=(), max_length=8, description="Retained raw evidence span IDs, not Evidence IDs."
    )
    evidence_refs: tuple[Text, ...] = Field(
        default=(), max_length=12,
        description="Current structured Evidence IDs from evidence_summary.",
    )
    depends_on_interpretations: tuple[Text, ...] = Field(default=(), max_length=6)
    knowledge_refs: tuple[Text, ...] = Field(default=(), max_length=6)
    hypothesis_refs: tuple[Text, ...] = Field(default=(), max_length=4)
    relation_to_hypothesis: Literal["INDICATES", "COUNTERINDICATES"] | None = "INDICATES"
    unresolved_preconditions: tuple[Text, ...] = Field(default=(), max_length=6)

    supersedes_ref: Text | None = Field(default=None, max_length=64)


class DiagnosisDecisionProposal(StrictModel):
    """The actionable part of delta is carried by the enclosing DiagnosisTurn."""

    decision: DiagnosisDecision
    case_revision: int = Field(ge=0)
    scope_revision: int = Field(ge=0)
    evidence_version: Text
    selected_hypotheses: tuple[Text, ...] = ()
    report_refs: tuple[Text, ...] = ()
    anchors: tuple[FaultAnchor, ...] = ()
    causal_adequacy: DecisionBasis | None = None
    explained_symptoms: tuple[Text, ...] = ()
    alternatives: tuple[AlternativeJudgment, ...] = ()
    contradictions: tuple[ContradictionJudgment, ...] = ()
    blocking_unknown_refs: tuple[Text, ...] = ()
    investigation_value: Text | None = None
    follow_up: Text | None = None


class DiagnosisResult(StrictModel):
    """Historical result recorded in the Case by the successful Host commit."""

    case_id: str
    case_revision: int
    proposal: DiagnosisDecisionProposal
    localization: dict[str, str]
    mechanisms: dict[str, str]
    configuration_sources: dict[str, ConfigPath] = {}
    anchor_bindings: dict[str, FaultAnchorBinding] = {}
    fault_reasons: dict[str, str] = {}
    evidence_versions: dict[str, VersionAnchor]
    evidence_ids: tuple[str, ...] = ()
    config_epoch: str | None = None
    semantic_profile_digests: tuple[str, ...] = ()
    host_admission: Literal["ACCEPTED_GROUNDED_AGENT_JUDGMENT"] = "ACCEPTED_GROUNDED_AGENT_JUDGMENT"

    @model_validator(mode="before")
    @classmethod
    def read_historical_anchors(cls, value: object) -> object:
        # Old SQLite results used subject_key in the embedded proposal. Decode only
        # saved results here, without admitting the legacy field in model proposals.
        if not isinstance(value, dict) or not isinstance(proposal := value.get("proposal"), dict):
            return value
        if not isinstance(saved := proposal.get("anchors", ()), (tuple, list)):
            return value
        anchors = []
        for anchor in saved:
            if isinstance(anchor, dict) and "subject_key" in anchor:
                anchor = dict(anchor)
                subject = anchor.pop("subject_key")
                anchor.setdefault("localization", subject)
            anchors.append(anchor)
        return {**value, "proposal": {**proposal, "anchors": anchors}}
