"""Version-bound L5 proposals and Host-committed diagnosis results."""

from typing import Annotated, Literal

from pydantic import Field, JsonValue, StringConstraints, model_validator
from pydantic_core import PydanticCustomError

from anthill.contracts.base import StrictModel
from anthill.contracts.cognition import BoundRef
from anthill.contracts.enums import DiagnosisDecision, EvidenceOrigin
from anthill.contracts.evidence import ConfigPath, VersionAnchor
from anthill.contracts.evidence_access import EvidenceQuote, EvidenceSpan
from anthill.contracts.network import ReadScope

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1600)]
DirectBasisRef = Annotated[Text, Field(pattern="^(E[1-9][0-9]*$|ev:|span:|claim:)")]
EvaluationRef = Annotated[Text, Field(pattern="^v:")]
HypothesisRef = Annotated[Text, Field(json_schema_extra={"pattern": "^hyp:"})]


ConfigFaultKind = Literal["INCORRECT", "EXTRANEOUS", "MISSING"]
ConfigToken = Annotated[str, StringConstraints(
    min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_][A-Za-z0-9_.:/+-]*$",
)]


class ExpectedConfigEntry(StrictModel):
    """A literal command or token prefix, never an effective configuration assertion."""

    match: Literal["EXACT_ENTRY", "ENTRY_PREFIX"] = Field(
        description="Use ENTRY_PREFIX for absence of a literal command family in its view, "
                    "EXACT_ENTRY for one fully specified entry.",
    )
    tokens: tuple[ConfigToken, ...] = Field(min_length=1, max_length=32)


class FaultAnchor(StrictModel):
    """Agent's localization of a specific configuration entry or observed state."""

    hypothesis_ref: Text = Field(description="Selected hyp: ID or an alias bound by the paired reasoning update.")
    kind: Literal["CONFIGURATION", "NON_CONFIGURATION"] = Field(
        description="CONFIGURATION requires a configuration source from the anchored device. Use NON_CONFIGURATION for an observed-state subject.",
    )
    device: Text
    localization: Text = Field(
        description="Specific configuration object or observed state in operator-facing terms.",
    )
    evidence_ref: Text = Field(
        description="Applicable delivered Evidence ID. Replayed CLI configuration anchors require span_ref.",
    )
    span_ref: Text | EvidenceQuote | None = Field(
        default=None,
        description="A retained stdout span, a delivered receipt with optional byte coordinates, or an exact quote from the anchored observation.",
    )
    contribution: Text
    # Historical commits carry neither field. Their original localization is not reclassified.
    fault_kind: ConfigFaultKind | None = Field(default=None, exclude_if=lambda value: value is None)
    expected_spec: ExpectedConfigEntry | None = Field(default=None, exclude_if=lambda value: value is None)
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
    span: EvidenceSpan | None = None  # Content identity and the recorded source of this Span.
    citation_receipt_ids: tuple[str, ...] = ()  # Confirmed delivery to the producer of this citation.
    claims: tuple[BoundRef, ...] = Field(default=(), exclude_if=lambda value: not value)
    anchor_object: str | None = None
    anchor_entry: str | None = None
    fault_kind: ConfigFaultKind | None = Field(default=None, exclude_if=lambda value: value is None)
    expected_spec: ExpectedConfigEntry | None = Field(default=None, exclude_if=lambda value: value is None)
    scope_range: tuple[int, int] | None = Field(default=None, exclude_if=lambda value: value is None)


class DiagnosisBasisBinding(StrictModel):
    """Source bindings for one explicitly adopted reference."""

    reference: str
    claims: tuple[BoundRef, ...] = ()
    sources: tuple[FaultAnchorBinding, ...]


class ResponseAnchor(StrictModel):
    model_config = {"json_schema_extra": {"allOf": [
        {
            "if": {"required": ["kind"], "properties": {"kind": {"const": "NON_CONFIGURATION"}}},
            "then": {"properties": {"fault_kind": {"type": "null"}}},
            "else": {"required": ["fault_kind"], "properties": {"fault_kind": {"type": "string"}}},
        },
        {
            "if": {"required": ["fault_kind"], "properties": {"fault_kind": {"const": "MISSING"}}},
            "then": {"required": ["expected_spec"], "properties": {
                "entry": {"type": "null"}, "expected_spec": {"type": "object"},
            }},
            "else": {"properties": {
                "entry": {"type": "string"}, "expected_spec": {"type": "null"},
            }},
        },
    ]}}

    device: Text
    object: Text = Field(
        description="Configuration scope (global or an exact existing view/header) or observed-state subject.",
    )
    entry: Text | None = Field(
        description="Exact existing entry/state, or null for MISSING; never invent a line for an omission.",
    )
    evidence: Text = Field(
        description="Cite one delivered source. For MISSING, cite a span of a complete configuration capture. Confirmed spans of the same stdout may jointly cover it.",
    )
    kind: Literal["CONFIGURATION", "NON_CONFIGURATION"] = "CONFIGURATION"
    fault_kind: ConfigFaultKind | None = Field(
        default=None, description="Required for CONFIGURATION only; INCORRECT, EXTRANEOUS or MISSING.",
    )
    expected_spec: ExpectedConfigEntry | None = Field(
        default=None,
        description="MISSING only. Match an exact explicit command or identifying token prefix at the scope's "
                    "direct level. This does not assert intent, effective configuration or causality.",
    )
    destination: Text | None = None
    fault_port: Text | None = None
    fault_reason: Text | None = None

    @model_validator(mode="after")
    def require_consistent_location(self) -> "ResponseAnchor":
        field = None
        if (self.kind == "CONFIGURATION") != (self.fault_kind is not None):
            field = "fault_kind"
        elif (self.fault_kind == "MISSING") != (self.entry is None):
            field = "entry"
        elif (self.fault_kind == "MISSING") != (self.expected_spec is not None):
            field = "expected_spec"
        if field:
            raise PydanticCustomError(
                "configuration_anchor_fields",
                "CONFIGURATION requires fault_kind. For MISSING use entry=null and expected_spec; "
                "otherwise use an existing entry and no expected_spec.",
                {"field": field},
            )
        return self


class SelectedMechanism(StrictModel):
    hypothesis: HypothesisRef = Field(description="Current, delivered Hypothesis version_ref.")
    evaluations: tuple[EvaluationRef, ...] = Field(
        min_length=1, max_length=16,
        description="Independent evaluation references already confirmed delivered through REPORT.",
    )
    anchor: ResponseAnchor


class SymptomExplanation(StrictModel):
    symptom: Text = Field(description="Exact symptom_id from the Task.")
    explanation: Text
    hypotheses: tuple[HypothesisRef, ...] = Field(
        default=(), max_length=16, description="Selected mechanisms explaining this symptom. Required when selecting multiple mechanisms.",
    )


class DecisionBasis(StrictModel):
    """Agent interpretation grounded in current Evidence."""

    rationale: Text
    evidence_refs: tuple[Text, ...] = Field(
        default=(), description="Current delivered Evidence IDs. Use anchors.span_ref for exact raw citations.",
    )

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
    hypothesis_ref: HypothesisRef = Field(description="Current delivered version of an unselected hypothesis.")
    disposition: Literal["REFUTED", "SAME_RCA", "COEXISTS", "CHANGES_RCA", "UNRESOLVED"]
    anchor_evidence_ref: Text | None = Field(default=None, description="Current delivered Evidence ID for the alternative anchor.")


class ContradictionJudgment(StrictModel):
    rationale: Text
    evidence_refs: tuple[Text, ...] = Field(default=(), description="Current delivered Evidence IDs for the contradiction.")
    disposition: Literal["SUPERSEDED_BY_REVISION", "NON_DECISIVE", "DECISIVE"]

    @model_validator(mode="after")
    def require_basis(self) -> "ContradictionJudgment":
        if not self.evidence_refs:
            raise PydanticCustomError(
                "diagnosis_contradiction_basis_required",
                "Supply a current Evidence ID in evidence_refs.",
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


class ConcludeAction(StrictModel):
    """Select the independently supported mechanisms and explain the task symptoms."""

    kind: Literal["CONCLUDE"] = "CONCLUDE"
    summary: Text
    selected: tuple[SelectedMechanism, ...] = Field(min_length=1, max_length=16)
    basis: tuple[DirectBasisRef, ...] = Field(
        min_length=1, max_length=32,
        description="Cite a delivered evidence_ref, substantive evidence_id or Claim ID. Cite independent evaluations in selected[].evaluations.",
    )
    explained_symptoms: tuple[Text | SymptomExplanation, ...] = Field(
        min_length=1, max_length=32,
        description="For one symptom explain it in text. For multiple symptoms give each Task ID and explanation.",
    )
    alternatives: tuple[AlternativeJudgment, ...] = Field(
        default=(), description="Optional dispositions of committed, unselected hypotheses.",
    )
    contradictions: tuple[ContradictionJudgment, ...] = ()
    limitations: tuple[Text, ...] = Field(default=(), max_length=16)
    unresolved: tuple[Text, ...] = Field(
        default=(), max_length=16,
        description="Remaining conditions that do not prevent explaining the Task symptoms.",
    )


class PartialAction(StrictModel):
    """State an evidence-grounded diagnosis with remaining causal or localization limits."""

    kind: Literal["PARTIAL"] = "PARTIAL"
    summary: Text
    basis: tuple[DirectBasisRef, ...] = Field(
        default=(), max_length=32, description="Cite a delivered evidence_ref, substantive evidence_id or Claim ID.",
    )
    hypotheses: tuple[HypothesisRef, ...] = Field(default=(), max_length=16)
    evaluations: tuple[EvaluationRef, ...] = Field(
        default=(), max_length=16, description="Delivered independent evaluations explicitly adopted.",
    )
    unresolved: tuple[Text, ...] = Field(min_length=1, max_length=16)
    limitations: tuple[Text, ...] = Field(default=(), max_length=16)
    follow_up: Text | None = None


class AbstainAction(StrictModel):
    """Stop with an explicit reason and optional material limits."""

    kind: Literal["ABSTAIN"] = "ABSTAIN"
    reason: Text
    limitations: tuple[Text, ...] = Field(default=(), max_length=16)
    unresolved: tuple[Text, ...] = Field(default=(), max_length=8)
    follow_up: Text | None = None


TerminalAction = ConcludeAction | PartialAction | AbstainAction


class DiagnosisDecisionProposal(StrictModel):
    """A version-bound diagnosis proposal for Case result admission."""

    decision: DiagnosisDecision
    case_revision: int = Field(ge=0)
    scope_revision: int = Field(ge=0)
    evidence_version: Text
    selected_hypotheses: tuple[Text, ...] = ()
    evaluation_refs: tuple[Text, ...] = ()
    anchors: tuple[FaultAnchor, ...] = ()
    explained_symptoms: tuple[Text, ...] = ()
    alternatives: tuple[AlternativeJudgment, ...] = ()
    contradictions: tuple[ContradictionJudgment, ...] = ()
    follow_up: Text | None = None
    summary: Text | None = None
    basis: tuple[Text, ...] = ()
    unresolved: tuple[Text, ...] = ()
    limitations: tuple[Text, ...] = ()
    symptom_explanations: tuple[SymptomExplanation, ...] = ()
    hypothesis_bindings: tuple[BoundRef, ...] = ()
    mechanism_versions: dict[str, int] = {}
    evaluations_by_hypothesis: dict[str, tuple[str, ...]] = {}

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
    basis_bindings: tuple[DiagnosisBasisBinding, ...] = ()
    action_identity: tuple[str, str] | None = None
    action_digest: str | None = None
    config_epoch: str | None = None
    semantic_profile_digests: tuple[str, ...] = ()
    host_admission: Literal["ACCEPTED_GROUNDED_AGENT_JUDGMENT"] = "ACCEPTED_GROUNDED_AGENT_JUDGMENT"

    @property
    def diagnostic_decision(self) -> Literal["complete", "partial", "abstain"]:
        return {
            DiagnosisDecision.CONCLUDE: "complete",
            DiagnosisDecision.PARTIAL: "partial",
            DiagnosisDecision.ABSTAIN: "abstain",
        }[self.proposal.decision]
