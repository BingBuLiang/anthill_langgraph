"""Host-owned communication identity and closed, role-specific payloads."""

from enum import StrEnum
from hashlib import sha256
from json import dumps
from typing import Annotated, Literal, Self

from pydantic import Field, StringConstraints, model_validator

from anthill.contracts.base import StrictModel
from anthill.contracts.cognition import BoundRef, EvidenceAssessment
from anthill.contracts.evidence import Coverage
from anthill.contracts.verification import InvestigationProgress, Ref, ReportRationale, VerificationReferenceIssue
from anthill.contracts.scopes import InvestigationTarget
from pydantic_core import PydanticCustomError

NonBlank = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Identity = Annotated[str, StringConstraints(min_length=1)]
SCOPING_ROLE = "diagnosis.scoping"
AgentRole = Literal["diagnosis.scoping", "diagnosis.general", "diagnosis.verifier"]


def root_task_ref(case_id: str, task_revision: int) -> str:
    """Case identity plus the actual immutable TaskContract revision."""
    return "task:" + dumps((case_id, task_revision), ensure_ascii=False, separators=(",", ":"))


class AgentEndpoint(StrictModel):
    role: AgentRole


class CommunicationAction(StrictModel):
    """A trusted Host invocation and call ID, scoped by the Envelope sender."""

    invocation: Identity
    call_id: Identity


class ContextStatement(StrictModel):
    statement: NonBlank
    epistemic_status: Literal["OBSERVED", "INFERRED", "CANDIDATE"]
    source_refs: tuple[Identity, ...] = Field(min_length=1)


class UnresolvedPremise(StrictModel):
    premise: NonBlank
    impact_on_diagnosis: NonBlank
    source_refs: tuple[Identity, ...] = ()


class _ScopingContextPayload(StrictModel):
    network_context: tuple[ContextStatement, ...] = ()
    functional_dependencies: tuple[ContextStatement, ...] = ()
    unresolved_premises: tuple[UnresolvedPremise, ...] = ()
    limitations: tuple[NonBlank, ...] = ()


class ScopingHandoffPayload(_ScopingContextPayload):
    handoff_readiness: Literal["SUFFICIENT", "PARTIAL"]

    @model_validator(mode="after")
    def require_grounded_context(self) -> Self:
        if self.handoff_readiness == "SUFFICIENT" and not (
            self.network_context or self.functional_dependencies
        ):
            raise ValueError("SUFFICIENT requires a sourced network or function statement")
        return self


class ScopingRequestPayload(StrictModel):
    kind: Literal["SCOPING"] = "SCOPING"
    question: NonBlank
    purpose: NonBlank
    context_cues: tuple[Identity, ...] = ()
    focus_devices: tuple[Identity, ...] = ()


class ScopingReportPayload(_ScopingContextPayload):
    kind: Literal["SCOPING"] = "SCOPING"
    answer_status: Literal["ANSWERED", "PARTIAL", "UNANSWERED"]



CausalScope = Literal[
    "POSSIBLE_CAUSE", "ACTUAL_FAULT_CONTRIBUTION", "PRIMARY_CAUSE", "SOLE_CAUSE",
]
VerificationScope = Literal["PREMISE_ONLY", "FULL_MECHANISM"]


class VerificationPurpose(StrEnum):
    CONFIRM_MECHANISM = "CONFIRM_MECHANISM"
    FALSIFY_MECHANISM = "FALSIFY_MECHANISM"
    DISTINGUISH_HYPOTHESES = "DISTINGUISH_HYPOTHESES"
    RESOLVE_CAUSAL_LINK = "RESOLVE_CAUSAL_LINK"
    DISCOVER_DEPENDENCY = "DISCOVER_DEPENDENCY"
    RESOLVE_CONTRADICTION = "RESOLVE_CONTRADICTION"


def _validate_request_fields(
    *,
    purpose: VerificationPurpose,
    hypothesis_refs: tuple[str, ...],
    object_refs: tuple[str, ...],
    evidence_refs: tuple[str, ...],
    span_refs: tuple[str, ...],
) -> None:
    for name, refs in (
        ("hypothesis_refs", hypothesis_refs),
        ("object_refs", object_refs),
        ("evidence_refs", evidence_refs),
        ("span_refs", span_refs),
    ):
        if len(set(refs)) != len(refs):
            raise PydanticCustomError(
                "diagnosis_duplicate_goal_ref", "Use unique refs in this field.",
                {"field": name},
            )
    if (
        purpose
        in {
            VerificationPurpose.CONFIRM_MECHANISM,
            VerificationPurpose.FALSIFY_MECHANISM,
        }
        and not hypothesis_refs
    ):
        raise PydanticCustomError(
            "diagnosis_missing_goal_hypothesis",
            "Confirming or falsifying needs a hypothesis ref.",
            {"field": "hypothesis_refs"},
        )
    if (
        purpose is VerificationPurpose.DISTINGUISH_HYPOTHESES
        and len(hypothesis_refs) < 2
    ):
        raise PydanticCustomError(
            "diagnosis_distinguish_hypotheses",
            "Include at least two distinct hypothesis refs.",
            {"field": "hypothesis_refs"},
        )


class VerificationTargetBinding(StrictModel):
    hypothesis: BoundRef
    mechanism_version: int = Field(ge=1)
    mechanism: Ref
    fault_targets: tuple[Ref, ...]


class VerificationRequestPayload(StrictModel):
    """Host-bound content of the formal verification REQUEST."""

    conclusion_scope: Ref | None = None
    causal_scope: CausalScope | None = None
    verification_scope: VerificationScope = "PREMISE_ONLY"

    kind: Literal["VERIFICATION"] = "VERIFICATION"
    targets: tuple[InvestigationTarget, ...] = Field(default=(), max_length=4)

    request_ref: Ref
    case_id: Ref
    diagnosis_revision: int = Field(strict=True, ge=0)
    question: str = Field(min_length=1)
    purpose: VerificationPurpose

    # Proposed references resolved by the Host. A reference is NOT authority.
    requested_scope_ref: Ref
    hypothesis_refs: tuple[Ref, ...] = ()
    hypothesis_bindings: tuple[BoundRef, ...] = ()
    target_bindings: tuple[VerificationTargetBinding, ...] = ()
    object_refs: tuple[Ref, ...] = ()
    span_refs: tuple[Ref, ...] = Field(default=(), max_length=8)
    evidence_refs: tuple[Ref, ...] = ()
    reference_cues: tuple[Ref, ...] = Field(default=(), max_length=12)
    expected_decision_impact: str = Field(min_length=1)
    mechanism_subject: Ref | None = None
    mechanism_statement: Ref | None = None
    mechanism_version: int | None = Field(default=None, ge=1)
    mechanism_fault_targets: tuple[Ref, ...] = ()

    @property
    def subject_ref(self) -> str:
        return self.mechanism_subject or self.request_ref

    @property
    def proposition(self) -> str:
        return self.mechanism_statement or self.question


    @model_validator(mode="after")
    def validate_purpose_and_refs(self) -> "VerificationRequestPayload":
        _validate_request_fields(
            purpose=self.purpose,
            hypothesis_refs=self.hypothesis_refs,
            object_refs=self.object_refs,
            evidence_refs=self.evidence_refs,
            span_refs=self.span_refs,
        )
        return self


class VerificationReport(StrictModel):
    """An independent HVA submission, distinct from a Host execution status."""

    request_ref: Ref
    case_id: Ref
    assignment_ref: Ref
    report_ref: Ref
    native_invocation: Ref | None = None
    native_call_id: Ref | None = None
    conclusion: EvidenceAssessment | None = None
    rationale: ReportRationale | None = None
    coverage: VerificationScope | None = None
    target_ref: Ref | None = None
    target_version: int | None = None
    scope_revision: int | None = None
    task_revision: int | None = None
    mechanism: Ref | None = None
    fault_targets: tuple[Ref, ...] = ()
    basis_refs: tuple[Ref, ...] = ()
    material: tuple[BoundRef, ...] = ()
    claims: tuple[BoundRef, ...] = ()
    claim_sources: dict[str, tuple[str, ...]] = Field(default_factory=dict, exclude_if=lambda value: not value)
    material_receipts: dict[str, tuple[str, ...]] = Field(default_factory=dict, exclude_if=lambda value: not value)
    reviewed_report_refs: tuple[Ref, ...] = ()
    answer: str = Field(min_length=1)
    evidence_refs: tuple[Ref, ...] = ()
    discovered_object_refs: tuple[Ref, ...] = ()
    reason_codes: tuple[Ref, ...] = ()
    decision_impact: str = Field(min_length=1)

    execution_outcome: Literal["COMPLETED", "PARTIAL"]
    agent_reported: Literal[True]
    stop_reason: Ref
    closing_reason: Ref | None = None
    interaction_error: Ref | None = None
    goal_question: Ref | None = None
    rounds: int = Field(ge=0)
    unresolved_conditions: tuple[Ref, ...] = ()
    limitations: tuple[Ref, ...] = ()
    evidence_reason_codes: tuple[Ref, ...] = ()
    observation_refs: tuple[Ref, ...] = ()
    span_refs: tuple[Ref, ...] = ()
    read_statuses: tuple[Ref, ...] = ()
    read_coverages: tuple[Coverage | None, ...] = ()
    reference_issues: tuple[VerificationReferenceIssue, ...] = ()
    investigation: InvestigationProgress | None = None


class VerificationReportPayload(VerificationReport):
    kind: Literal["VERIFICATION"] = "VERIFICATION"


class CommunicationSourceProof(StrictModel):
    """Host-only identities from one or more actual, acknowledged inputs.

    No report body, raw text, or producer Receipt is delivered by this proof.
    A pin is a commitment to the material/version actually encountered, not an
    assertion that that material supports the communication.
    """

    observations: tuple[tuple[Identity, Identity], ...] = ()
    evidence: tuple[tuple[Identity, Identity], ...] = ()
    archives: tuple[tuple[Identity, Literal["stdout", "stderr"], Identity, int], ...] = ()
    topology: tuple[tuple[Identity, Identity, bool], ...] = ()
    skills: tuple[tuple[Identity, Identity, Identity, Identity], ...] = ()
    communications: tuple[Identity, ...] = ()
    inventory: Identity | None = None


class EnvelopeBase(StrictModel):
    message_id: Identity
    sender: AgentEndpoint
    receiver: AgentEndpoint
    case_ref: Identity
    task_ref: Identity
    correlation_ref: Identity | None = None
    case_revision: int = Field(strict=True, ge=0)
    scope_revision: int = Field(strict=True, ge=0)


class RequestEnvelope(EnvelopeBase):
    primitive: Literal["REQUEST"] = "REQUEST"
    payload: Annotated[
        ScopingRequestPayload | VerificationRequestPayload, Field(discriminator="kind"),
    ]

    @model_validator(mode="after")
    def validate_route(self) -> Self:
        if isinstance(self.payload, ScopingRequestPayload):
            accepted = (
                self.receiver.role == "diagnosis.scoping"
                and (
                    self.sender.role == "diagnosis.general" and self.correlation_ref is None
                    or self.sender.role == "diagnosis.verifier"
                    and self.correlation_ref is not None
                )
            )
        else:
            accepted = (
                self.sender.role == "diagnosis.general"
                and self.receiver.role == "diagnosis.verifier"
                and self.payload.case_id == self.case_ref
                and self.payload.request_ref == self.message_id
                and self.correlation_ref is None
            )
        if not accepted:
            raise ValueError("invalid communication request route")
        return self


class ReportEnvelope(EnvelopeBase):
    primitive: Literal["REPORT"] = "REPORT"
    correlation_ref: Identity
    payload: Annotated[
        ScopingReportPayload | VerificationReportPayload, Field(discriminator="kind"),
    ]

    @model_validator(mode="after")
    def validate_route(self) -> Self:
        if isinstance(self.payload, ScopingReportPayload):
            accepted = self.sender.role == "diagnosis.scoping" and self.receiver.role in {
                "diagnosis.general", "diagnosis.verifier",
            }
        else:
            accepted = (
                self.sender.role == "diagnosis.verifier"
                and self.receiver.role == "diagnosis.general"
                and self.payload.case_id == self.case_ref
            )
        if not accepted:
            raise ValueError("invalid communication report route")
        return self


class HandoffEnvelope(EnvelopeBase):
    primitive: Literal["HANDOFF"] = "HANDOFF"
    correlation_ref: None = None
    payload: ScopingHandoffPayload

    @model_validator(mode="after")
    def validate_route(self) -> Self:
        if self.sender.role != "diagnosis.scoping" or self.receiver.role != "diagnosis.general":
            raise ValueError("invalid communication handoff route")
        return self


CommunicationEnvelope = Annotated[
    RequestEnvelope | ReportEnvelope | HandoffEnvelope,
    Field(discriminator="primitive"),
]


def communication_message_id(
    envelope_primitive: Literal["REQUEST", "REPORT", "HANDOFF"],
    case_id: str,
    sender: AgentEndpoint,
    action: CommunicationAction,
) -> str:
    """Compute one stable message ID per actual Host action, not per proposal text."""
    key = (case_id, sender.role, action.invocation, action.call_id, envelope_primitive)
    return "communication:" + sha256(dumps(key, separators=(",", ":")).encode()).hexdigest()
