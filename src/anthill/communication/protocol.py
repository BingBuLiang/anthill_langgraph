"""Validate the committed parent, task version and assignment in one transaction."""

from collections.abc import Callable, Iterable, Mapping

from anthill.contracts.case import CaseRecord
from anthill.contracts.context_pack import ContextPack, EpochMatch
from anthill.contracts.evidence import EvidenceRecord
from anthill.contracts.verification import VerificationReferenceIssue
from anthill.communication.messages import (
    AgentEndpoint, AgentRole, CommunicationAction, communication_message_id,
    CommunicationEnvelope, ReportEnvelope, RequestEnvelope, VerificationReportPayload,
    VerificationPurpose, VerificationRequestPayload, VerificationTargetBinding, root_task_ref,
)
from anthill.contracts.enums import CaseStatus
from anthill.contracts.errors import ContractViolation
from anthill.contracts.scopes import InvestigationScope, InvestigationTarget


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


def accepted_request(
    case: CaseRecord, scope: InvestigationScope, sender: AgentEndpoint | None,
    action: CommunicationAction, role: AgentRole, *, lookup: Callable,
) -> RequestEnvelope:
    """Resolve a previously committed request inside the Host's checked transaction."""
    if sender is None:
        raise ContractViolation("REQUEST_AUTHORITY_UNAVAILABLE")
    ref = communication_message_id("REQUEST", case.case_id, sender, action)
    message = lookup(case.case_id, ref, receiver=AgentEndpoint(role=role))
    if (not isinstance(message, RequestEnvelope) or message.sender != sender
            or message.case_revision != case.revision or message.scope_revision != scope.revision):
        raise ContractViolation("REQUEST_NOT_COMMITTED")
    return message


def verification_request(
    *, case: CaseRecord, scope: InvestigationScope, sender: AgentEndpoint,
    origin: CommunicationAction, revision: int, target_bindings: tuple[VerificationTargetBinding, ...],
    full: bool, question: str, purpose: str, rationale: str,
    reference_cues: tuple[str, ...], focus_devices: tuple[str | InvestigationTarget, ...],
) -> RequestEnvelope:
    """The native call identifies a request, never its text or the current evidence snapshot."""
    bindings = tuple(target.hypothesis for target in target_bindings)
    identity = communication_message_id("REQUEST", case.case_id, sender, origin)
    target = target_bindings[0] if full else None
    request = VerificationRequestPayload(
        request_ref=identity, case_id=case.case_id, diagnosis_revision=revision,
        requested_scope_ref=scope.scope_id,
        question=question,
        purpose={"confirm": VerificationPurpose.CONFIRM_MECHANISM,
                 "challenge": VerificationPurpose.FALSIFY_MECHANISM,
                 "distinguish": VerificationPurpose.DISTINGUISH_HYPOTHESES}[purpose],
        expected_decision_impact=rationale,
        hypothesis_refs=tuple(pin.ref for pin in bindings),
        hypothesis_bindings=bindings, target_bindings=target_bindings,
        mechanism_version=target.mechanism_version if target else None,
        mechanism_subject=target.hypothesis.ref if target else None,
        mechanism_statement=target.mechanism if target else None,
        mechanism_fault_targets=target.fault_targets if target else (),
        causal_scope="ACTUAL_FAULT_CONTRIBUTION" if full else None,
        verification_scope="FULL_MECHANISM" if full else "PREMISE_ONLY",
        reference_cues=reference_cues,
        targets=tuple(InvestigationTarget(device=t) if isinstance(t, str) else t
                      for t in focus_devices),
    )
    return RequestEnvelope(
        message_id=identity, sender=sender,
        receiver=AgentEndpoint(role="diagnosis.verifier"), case_ref=case.case_id,
        task_ref=root_task_ref(case.case_id, case.task.revision),
        case_revision=case.revision + 1, scope_revision=scope.revision,
        payload=request,
    )


def verification_reference_issue(
    goal: VerificationRequestPayload,
    context: ContextPack,
    delivered_evidence: Mapping[str, EvidenceRecord],
) -> VerificationReferenceIssue | None:
    subjects = set()
    if goal.object_refs:
        active = {
            item.evidence_id: item.subject_key for item in context.evidence_summary
            if item.active and item.epoch_match is EpochMatch.MATCH
        }
        active.update({ref: row.subject_key for ref, row in delivered_evidence.items()})
        subjects = set(active.values())
    for field, requested, allowed, source in (
        ("case_id", (goal.case_id,), {context.case_id}, "context_pack.case_id"),
        (
            "requested_scope_ref",
            (goal.requested_scope_ref,),
            {context.investigation_scope.scope_id},
            "context_pack.investigation_scope.scope_id",
        ),
        (
            "hypothesis_refs",
            goal.hypothesis_refs,
            {item.ref for item in context.epistemic_state.hypotheses},
            "new or committed hypotheses",
        ),
        (
            "evidence_refs",
            goal.evidence_refs,
            delivered_evidence.keys(),
            "applicable Evidence delivered to GDA",
        ),
        (
            "object_refs",
            goal.object_refs,
            subjects,
            "subject_key of applicable Evidence in the assignment context or delivered to GDA",
        ),
    ):
        if invalid := tuple(sorted(set(requested) - allowed)):
            return VerificationReferenceIssue(
                field=f"goal.{field}",
                code="INVALID_GOAL_REFERENCE",
                invalid_refs=invalid,
                reference_source=source,
            )
    return None
