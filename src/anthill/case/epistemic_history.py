"""Versioned Host payloads committed alongside diagnosis events."""

from datetime import datetime
from hashlib import sha256
from typing import Literal

from pydantic import Field

from anthill.case.sqlite_store import DomainTransaction
from anthill.contracts.base import StrictModel
from anthill.contracts.case import TaskContract
from anthill.contracts.claims import AtomicClaim
from anthill.contracts.context_pack import ContextEpochs, KnowledgeSlice
from anthill.contracts.errors import ContractViolation
from anthill.contracts.goals import (
    VerificationAssignment,
    VerificationObligation,
    VerificationReport,
)
from anthill.knowledge.skills import SkillSessionState

EPISTEMIC_SCHEMA_VERSION = 4

_EPISTEMIC_EVENT_KINDS = {
    "verification_finding_committed",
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
    schema_version: Literal[4] = EPISTEMIC_SCHEMA_VERSION
    assignment: VerificationAssignment
    task: TaskContract
    epochs: ContextEpochs
    freshness_seconds: int = Field(gt=0)
    finding_claims: dict[str, AtomicClaim]
    obligations: tuple[VerificationObligation, ...] = ()
    knowledge: tuple[KnowledgeProjection, ...] = ()
    knowledge_deliveries: tuple[tuple[str, ...], ...] = ()
    visible_observation_refs: tuple[str, ...] = ()
    available_resources: dict[str, int]
    committed_at: datetime
    termination: Literal["REPORTED", "INTERRUPTED", "CHECKPOINT"]

    def validate_commit(
        self, tx: DomainTransaction, report: VerificationReport | None,
    ) -> None:
        assignment = self.assignment
        case_id = assignment.goal.case_id
        if tx.get(case_id).task != self.task:
            raise ContractViolation("EPISTEMIC_TASK_CHANGED")
        from anthill.case.orchestration.report_admission import (
            matches_assignment, native_report_action, report_assignment_started,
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
                not matches_assignment(report, assignment)
                or not any(native_report_action(event, report) for event in events)
                or report.scope_revision != assignment.granted_scope.revision
                or report.task_revision != self.task.revision
                or not report_assignment_started(events, assignment)
            ):
                raise ContractViolation("EPISTEMIC_REPORT_IDENTITY_MISMATCH")
            self.validate_report_material(tx, report, events)
        if not report_assignment_started(tx.diagnosis_events(case_id), assignment):
            raise ContractViolation("EPISTEMIC_ASSIGNMENT_NOT_STARTED")
        if report is not None and (report.case_id, report.goal_id, report.assignment_ref) != (
            case_id, assignment.goal.goal_id, assignment.assignment_ref,
        ):
            raise ContractViolation("EPISTEMIC_REPORT_IDENTITY_MISMATCH")
        finding_ids = {row.finding_id for row in tx.findings(case_id)}
        if not self.finding_claims.keys() <= finding_ids or (
            report is not None and not set(report.finding_refs) <= finding_ids
        ):
            raise ContractViolation("EPISTEMIC_FINDING_NOT_COMMITTED")

    def validate_report_material(
        self, tx: DomainTransaction, report: VerificationReport, events: tuple[dict, ...],
    ) -> None:
        from anthill.case.orchestration.cognition import evidence_pin, topology_ref

        case_id = report.case_id
        receipts = {
            f"receipt:{event['payload']['receipt_id']}": event["payload"]
            for event in events if event["kind"] == "evidence_window_delivered"
            and event["payload"].get("actor") == report.assignment_ref
            and event["payload"].get("substantive") is True
        }
        evidence = {row.evidence_id: row for row in tx.evidence(case_id)}
        for material in report.material:
            ref = material.ref
            if topology_ref(ref):
                continue
            if ref.startswith(("receipt:", "span:")):
                if ref.startswith("receipt:"):
                    receipt = receipts.get(ref)
                    origin = receipt["observation_id"] if receipt is not None else None
                else:
                    span = tx.span(case_id, ref)
                    origin = span.observation_id if span is not None else None
                if (
                    origin is None or tx.observation(case_id, origin) is None
                    or tx.invalidations(case_id, f"ev:{origin}:raw-cli")
                ):
                    raise ContractViolation(f"EPISTEMIC_REPORT_MATERIAL_UNAVAILABLE: {ref}")
                continue
            row = evidence.get(ref)
            if row is None or evidence_pin(row) != material.version:
                raise ContractViolation(f"EPISTEMIC_REPORT_MATERIAL_UNAVAILABLE: {ref}")
