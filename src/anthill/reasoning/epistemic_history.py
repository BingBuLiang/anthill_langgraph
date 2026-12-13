"""Versioned Host payloads committed alongside diagnosis events."""

from datetime import datetime
from hashlib import sha256
from typing import Literal

from pydantic import Field

from anthill.evidence.report_material import validate_report_material
from anthill.infrastructure.storage.sqlite_store import DomainTransaction
from anthill.communication.messages import CommunicationSourceProof
from anthill.contracts.base import StrictModel
from anthill.contracts.case import TaskContract
from anthill.contracts.context_pack import ContextEpochs, KnowledgeSlice
from anthill.contracts.errors import ContractViolation
from anthill.contracts.verification import VerificationAssignment
from anthill.communication.messages import VerificationReport
from anthill.knowledge.skills import SkillSessionState

EPISTEMIC_SCHEMA_VERSION = 6

_EPISTEMIC_EVENT_KINDS = {
    "verification_report", "verification_interrupted",
}


class KnowledgeProjection(StrictModel):
    ref: str
    slice: KnowledgeSlice
    projection_digest: str = Field(pattern=r"^[0-9a-f]{64}$")

    @classmethod
    def capture(cls, item: KnowledgeSlice) -> "KnowledgeProjection":
        return cls(
            ref=SkillSessionState.canonical_ref(item), slice=item,
            projection_digest=sha256(item.content.encode()).hexdigest(),
        )

    def integrity_ok(self) -> bool:
        digest = self.slice.content_digest
        return (
            len(digest) == 64 and all(char in "0123456789abcdef" for char in digest)
            and self == self.capture(self.slice)
        )


class EpistemicCommit(StrictModel):
    schema_version: Literal[6] = EPISTEMIC_SCHEMA_VERSION
    assignment: VerificationAssignment
    task: TaskContract
    epochs: ContextEpochs
    knowledge: tuple[KnowledgeProjection, ...] = ()
    knowledge_deliveries: tuple[tuple[str, ...], ...] = ()
    visible_observation_refs: tuple[str, ...] = ()
    communication_sources: CommunicationSourceProof | None = None
    available_resources: dict[str, int | None]
    committed_at: datetime
    termination: Literal["REPORTED", "INTERRUPTED"]

    def validate_commit(
        self, tx: DomainTransaction, report: VerificationReport | None,
    ) -> None:
        assignment = self.assignment
        case_id = assignment.granted_scope.case_id
        if tx.get(case_id).task != self.task:
            raise ContractViolation("EPISTEMIC_TASK_CHANGED")
        from anthill.communication.delivery import (
            matches_assignment, verification_request, native_report_action, report_assignment_started,
        )

        if report is not None and report.report_ref:

            events = tx.diagnosis_events(case_id)
            if any(
                event["kind"] == "verification_report"
                and event["payload"].get("report_ref") == report.report_ref
                for event in events
            ):
                raise ContractViolation("EPISTEMIC_REPORT_ALREADY_COMMITTED")
            if (
                not matches_assignment(report, assignment, verification_request(tx, assignment))
                or not any(native_report_action(event, report) for event in events)
                or report.scope_revision != assignment.granted_scope.revision
                or report.task_revision != self.task.revision
                or not report_assignment_started(events, assignment)
            ):
                raise ContractViolation("EPISTEMIC_REPORT_IDENTITY_MISMATCH")
            validate_report_material(tx, report, events)
        if not report_assignment_started(tx.diagnosis_events(case_id), assignment):
            raise ContractViolation("EPISTEMIC_ASSIGNMENT_NOT_STARTED")
        if report is not None and (report.case_id, report.request_ref, report.assignment_ref) != (
            case_id, assignment.request_ref, assignment.assignment_ref,
        ):
            raise ContractViolation("EPISTEMIC_REPORT_IDENTITY_MISMATCH")
