"""Host-owned communication identity and closed, role-specific payloads."""

from hashlib import sha256
from json import dumps
from typing import Annotated, Literal, Self

from pydantic import Field, StringConstraints, model_validator

from anthill.contracts.base import StrictModel
from anthill.contracts.goals import VerificationGoal, VerificationReport

NonBlank = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Identity = Annotated[str, StringConstraints(min_length=1)]
AgentRole = Literal["diagnosis.scoping", "diagnosis.general", "diagnosis.verifier"]


def root_task_ref(case_id: str, task_revision: int) -> str:
    """Case identity plus the actual immutable TaskContract revision."""
    return "task:" + dumps((case_id, task_revision), ensure_ascii=False, separators=(",", ":"))


class AgentEndpoint(StrictModel):
    role: AgentRole
    execution_ref: Identity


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


class VerificationRequestPayload(VerificationGoal):
    kind: Literal["VERIFICATION"] = "VERIFICATION"


class VerificationReportPayload(VerificationReport):
    kind: Literal["VERIFICATION"] = "VERIFICATION"

    @model_validator(mode="after")
    def require_formal_evaluation(self) -> Self:
        if not self.agent_reported or self.report_ref is None:
            raise ValueError("Host execution status is not a formal verification REPORT")
        return self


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
                    and self.correlation_ref == self.sender.execution_ref
                )
            )
        else:
            accepted = (
                self.sender.role == "diagnosis.general"
                and self.receiver.role == "diagnosis.verifier"
                and self.payload.case_id == self.case_ref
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
                and self.payload.assignment_ref == self.sender.execution_ref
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
    key = (case_id, sender.role, sender.execution_ref, action.invocation, action.call_id, envelope_primitive)
    return "communication:" + sha256(dumps(key, separators=(",", ":")).encode()).hexdigest()
