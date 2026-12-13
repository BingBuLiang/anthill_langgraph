from enum import StrEnum
from typing import Annotated, Literal

from pydantic import Field, StringConstraints, ValidationError, model_validator
from pydantic_core import InitErrorDetails, PydanticCustomError

from anthill.contracts.base import StrictModel
from anthill.evidence.excerpts import EvidenceQuote, EvidenceSpan
from anthill.evidence.records import ConfigPath, VersionAnchor
from anthill.evidence.status import EvidenceOrigin
from anthill.reasoning.records import BoundRef, Text

HypothesisRef = Annotated[Text, Field(json_schema_extra={"pattern": "^hyp:"})]
ConfigFaultKind = Literal["INCORRECT", "EXTRANEOUS", "MISSING"]
ConfigToken = Annotated[
    str,
    StringConstraints(
        min_length=1,
        max_length=128,
        pattern=r"^[A-Za-z0-9_][A-Za-z0-9_.:/+-]*$",
    ),
]


class DiagnosisDecision(StrEnum):
    """诊断提议，须经 Host 校验才能提交。"""

    CONCLUDE = "CONCLUDE"
    """提议结案（需经过 Host Gate 审核确认，不能等同于 CaseStatus.COMPLETED）。"""

    ABSTAIN = "ABSTAIN"

    PARTIAL = "PARTIAL"


class ExpectedConfigEntry(StrictModel):
    """A literal command or token prefix, never an effective configuration assertion."""

    match: Literal["EXACT_ENTRY", "ENTRY_PREFIX"] = Field(
        description="Use ENTRY_PREFIX for absence of a literal command family in its view, "
        "EXACT_ENTRY for one fully specified entry.",
    )
    tokens: tuple[ConfigToken, ...] = Field(min_length=1, max_length=32)


class FaultAnchor(StrictModel):
    """Agent's localization of a specific configuration entry or observed state."""

    hypothesis_ref: Text = Field(
        description="Selected hyp: ID or an alias bound by the paired reasoning update."
    )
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
    fault_kind: ConfigFaultKind | None = Field(default=None, exclude_if=lambda value: value is None)
    expected_spec: ExpectedConfigEntry | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    destination: Text | None = Field(
        default=None, description="CTBench destination-IP locator: one IPv4 or IPv6 address. Use it instead of fault_port when the category requires a destination.",
    )
    fault_port: Text | None = Field(
        default=None, description="CTBench fault-port locator: the exact interface identifier (for example Vlanif120), not a configuration command. Use it instead of destination for port categories.",
    )
    fault_reason: Text | None = Field(
        default=None, description="One allowed CTBench category label (for example 'interface IP error'), never prose. Put the causal explanation in the result summary and symptom explanation.",
    )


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
    citation_receipt_ids: tuple[
        str, ...
    ] = ()  # Confirmed delivery to the producer of this citation.
    claims: tuple[BoundRef, ...] = Field(default=(), exclude_if=lambda value: not value)
    anchor_object: str | None = None
    anchor_entry: str | None = None
    fault_kind: ConfigFaultKind | None = Field(default=None, exclude_if=lambda value: value is None)
    expected_spec: ExpectedConfigEntry | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    scope_range: tuple[int, int] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class DiagnosisBasisBinding(StrictModel):
    """Source bindings for one explicitly adopted reference."""

    reference: str
    claims: tuple[BoundRef, ...] = ()
    sources: tuple[FaultAnchorBinding, ...]


class ResponseAnchor(StrictModel):
    model_config = {
        "json_schema_extra": {
            "allOf": [
                {
                    "if": {
                        "required": ["kind"],
                        "properties": {"kind": {"const": "NON_CONFIGURATION"}},
                    },
                    "then": {"properties": {"fault_kind": {"type": "null"}}},
                    "else": {
                        "required": ["fault_kind"],
                        "properties": {"fault_kind": {"type": "string"}},
                    },
                },
                {
                    "if": {
                        "required": ["fault_kind"],
                        "properties": {"fault_kind": {"const": "MISSING"}},
                    },
                    "then": {
                        "required": ["expected_spec"],
                        "properties": {
                            "entry": {"type": "null"},
                            "expected_spec": {"type": "object"},
                        },
                    },
                    "else": {
                        "properties": {
                            "entry": {"type": "string"},
                            "expected_spec": {"type": "null"},
                        }
                    },
                },
            ]
        }
    }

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
        default=None,
        description="Required for CONFIGURATION only; INCORRECT, EXTRANEOUS or MISSING.",
    )
    expected_spec: ExpectedConfigEntry | None = Field(
        default=None,
        description="MISSING only. Match an exact explicit command or identifying token prefix at the scope's "
        "direct level. This does not assert intent, effective configuration or causality.",
    )
    destination: Text | None = Field(
        default=None, description="CTBench destination-IP locator: one IPv4 or IPv6 address. Use it instead of fault_port when the category requires a destination.",
    )
    fault_port: Text | None = Field(
        default=None, description="CTBench fault-port locator: the exact interface identifier (for example Vlanif120), not a configuration command. Use it instead of destination for port categories.",
    )
    fault_reason: Text | None = Field(
        default=None, description="One allowed CTBench category label (for example 'interface IP error'), never prose. Put the causal explanation in the result summary and symptom explanation.",
    )

    @model_validator(mode="before")
    @classmethod
    def require_consistent_location(cls, value):
        if not isinstance(value, dict):
            return value
        kind, fault = value.get("kind", "CONFIGURATION"), value.get("fault_kind")
        issues: list[InitErrorDetails] = []

        def issue(field, requirement, next_step):
            issues.append(InitErrorDetails(
                type=PydanticCustomError(
                    "configuration_anchor_fields",
                    "The field does not meet the selected anchor type's requirements.",
                    {"requirement": requirement, "next_step": next_step, "value_present": field in value},
                ),
                loc=(field,), input=value.get(field),
            ))

        if kind not in ("CONFIGURATION", "NON_CONFIGURATION"):
            issue("kind", "Use CONFIGURATION or NON_CONFIGURATION.",
                  "Choose whether the anchor identifies a configuration entry or an observed state.")
        elif kind == "NON_CONFIGURATION" and fault is not None:
            issue("fault_kind", "NON_CONFIGURATION allows only null or omitted fault_kind.",
                  "Omit fault_kind or set it to null for a NON_CONFIGURATION anchor.")
        elif kind == "CONFIGURATION" and fault not in ("MISSING", "INCORRECT", "EXTRANEOUS"):
            issue("fault_kind", "CONFIGURATION requires MISSING, INCORRECT, or EXTRANEOUS.",
                  "Choose the type supported by the cited configuration.")
        elif kind == "CONFIGURATION" and fault == "MISSING":
            if "entry" not in value or value["entry"] is not None:
                issue("entry", "MISSING requires an explicit null entry and an expected_spec.",
                      "Set entry to null. Put the absent command or identifying prefix in expected_spec, "
                      "not a line naming the enclosing configuration scope.")
            if not isinstance(value.get("expected_spec"), (dict, ExpectedConfigEntry)):
                issue("expected_spec", "MISSING requires an expected_spec object with match and tokens.",
                      "Supply match as EXACT_ENTRY or ENTRY_PREFIX and its literal tokens; keep entry null.")
        elif kind in ("CONFIGURATION", "NON_CONFIGURATION"):
            if value.get("entry") is None:
                issue("entry", "This anchor requires the exact observed entry or state, not null.",
                      "Supply the existing configuration entry or observed state from the cited source.")
            if value.get("expected_spec") is not None:
                issue("expected_spec", "Only CONFIGURATION with fault_kind=MISSING uses expected_spec.",
                      "Remove expected_spec or set it to null; retain the observed entry.")
        if issues:
            raise ValidationError.from_exception_data(cls.__name__, issues)
        return value


class SymptomExplanation(StrictModel):
    symptom: Text = Field(description="Exact symptom_id from the Task.")
    explanation: Text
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
    evaluation_refs: tuple[Text, ...] = ()
    anchors: tuple[FaultAnchor, ...] = ()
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
    evaluations_by_hypothesis: dict[str, tuple[str, ...]] = {}
