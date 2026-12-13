"""Validate the committed parent, task version and assignment in one transaction."""

from collections.abc import Callable, Iterable

from anthill.contracts.case import CaseRecord
from anthill.communication.messages import (
    CommunicationEnvelope, ReportEnvelope, RequestEnvelope, VerificationReportPayload,
    VerificationRequestPayload, root_task_ref,
)
from anthill.contracts.enums import CaseStatus
from anthill.contracts.errors import ContractViolation
from anthill.contracts.scopes import InvestigationScope


def validate_communication(
    envelope: CommunicationEnvelope,
    case: CaseRecord,
    scope: InvestigationScope,
    *,
    lookup: Callable,
    events: Callable[[], Iterable[dict]],
) -> None:
    case_id = envelope.case_ref
    if case_id != case.case_id or scope.case_id != case_id:
        raise ContractViolation("COMMUNICATION_ACCEPTANCE_CONTEXT_CHANGED")
    if envelope.task_ref != root_task_ref(case_id, case.task.revision):
        raise ContractViolation("COMMUNICATION_TASK_MISMATCH")
    if (
        case.status is not CaseStatus.RUNNING
        or case.revision != envelope.case_revision
        or scope.revision != envelope.scope_revision
        or scope.task_contract_revision != case.task.revision
    ):
        raise ContractViolation("COMMUNICATION_ACCEPTANCE_CONTEXT_CHANGED")
    if isinstance(envelope, RequestEnvelope) and envelope.sender.role == "diagnosis.verifier":
        assert envelope.correlation_ref is not None
        parent = lookup(case_id, envelope.correlation_ref, receiver=envelope.sender)
        if (
            not isinstance(parent, RequestEnvelope)
            or not isinstance(parent.payload, VerificationRequestPayload)
            or parent.task_ref != envelope.task_ref
            or not any(
                event["kind"] == "verification_assignment"
                and isinstance(event["payload"], dict)
                and event["payload"].get("request_ref") == parent.message_id
                for event in events()
            )
        ):
            raise ContractViolation("COMMUNICATION_PARENT_REQUEST_MISMATCH")
    if isinstance(envelope, ReportEnvelope):
        request = lookup(case_id, envelope.correlation_ref, receiver=envelope.sender)
        if (
            not isinstance(request, RequestEnvelope)
            or request.sender != envelope.receiver
            or request.task_ref != envelope.task_ref
            or request.payload.kind != envelope.payload.kind
        ):
            raise ContractViolation("COMMUNICATION_REQUEST_MISMATCH")
        if isinstance(envelope.payload, VerificationReportPayload):
            assert isinstance(request.payload, VerificationRequestPayload)
            if envelope.payload.request_ref != request.message_id or not any(
                event["kind"] == "verification_assignment"
                and isinstance(event["payload"], dict)
                and event["payload"].get("request_ref") == request.message_id
                and event["payload"].get("assignment_ref") == envelope.payload.assignment_ref
                for event in events()
            ):
                raise ContractViolation("COMMUNICATION_VERIFICATION_GOAL_MISMATCH")
