"""Versioned Host payloads committed alongside diagnosis events."""

from datetime import datetime
from hashlib import sha256
from typing import Literal

from pydantic import Field

from anthill.case.orchestration.assessment_projection import AssessmentContext
from anthill.case.sqlite_store import DomainTransaction
from anthill.contracts.base import StrictModel
from anthill.contracts.case import TaskContract
from anthill.contracts.claims import AtomicClaim
from anthill.contracts.context_pack import ContextEpochs, KnowledgeSlice
from anthill.contracts.errors import ContractViolation
from anthill.contracts.goals import (
    AssessmentRecord,
    GoalAnalysis,
    VerificationAssignment,
    VerificationCognitionRecord,
    VerificationObligation,
    VerificationReport,
)
from anthill.knowledge.skills import SkillSessionState

EPISTEMIC_SCHEMA_VERSION = 3

_EPISTEMIC_EVENT_KINDS = {
    "verification_assessment_committed", "verification_finding_committed",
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
    schema_version: Literal[3] = EPISTEMIC_SCHEMA_VERSION
    assignment: VerificationAssignment
    task: TaskContract
    hypothesis_revisions: dict[str, int]
    interpretation_revisions: dict[str, int]
    epochs: ContextEpochs
    freshness_seconds: int = Field(gt=0)
    context: AssessmentContext
    records: tuple[AssessmentRecord, ...] = ()
    cognition: tuple[VerificationCognitionRecord, ...] = ()
    goal_analysis: GoalAnalysis | None = None
    goal_analysis_history: tuple[GoalAnalysis, ...] = ()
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
        if report is not None and report.report_ref:
            from anthill.case.orchestration.report_admission import (
                matches_assignment, native_report_action, report_assignment_started,
            )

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
        if report is not None and not report.report_ref and (
            (report.case_id, report.goal_id, report.assignment_ref, report.accepted_assessments)
            != (case_id, assignment.goal.goal_id, assignment.assignment_ref, self.records)
            or report.goal_analysis != self.goal_analysis
            or report.goal_analysis_history != self.goal_analysis_history
        ):
            raise ContractViolation("EPISTEMIC_REPORT_IDENTITY_MISMATCH")
        record_ids = {row.assessment_id for row in self.records}
        if len(record_ids) != len(self.records):
            raise ContractViolation("EPISTEMIC_DUPLICATE_ASSESSMENT")
        cognition_ids = set()
        for row in self.cognition:
            if row.assignment_ref != assignment.assignment_ref or row.ref in cognition_ids or (
                row.supersedes is not None and row.supersedes not in cognition_ids
            ):
                raise ContractViolation(f"EPISTEMIC_COGNITION_IDENTITY_MISMATCH: {row.ref}")
            cognition_ids.add(row.ref)
        if report is not None and (
            not set(report.cognition_refs) <= cognition_ids
            or not set(report.reported_assessment_refs) <= record_ids
        ):
            raise ContractViolation("EPISTEMIC_REPORT_REFERENCE_MISMATCH")
        for event in tx.diagnosis_events(case_id):
            if event.get("kind") not in _EPISTEMIC_EVENT_KINDS:
                continue
            raw = event.get("epistemic_commit")
            payload = event.get("payload")
            if not isinstance(raw, dict) or not isinstance(payload, dict):
                continue
            prior_rows = payload.get("accepted_assessments", raw.get("records", []))
            if not isinstance(prior_rows, list):
                continue
            current = {row.assessment_id: row for row in self.records}
            for item in prior_rows:
                if isinstance(item, dict) and isinstance(ref := item.get("assessment_id"), str):
                    if ref in current and AssessmentRecord.model_validate(item) != current[ref]:
                        raise ContractViolation(f"EPISTEMIC_ASSESSMENT_COLLISION:{ref}")
        findings = {row.finding_id for row in tx.findings(case_id)}
        evidence = {row.evidence_id for row in tx.evidence(case_id, include_invalid=True)}
        claimed_findings = set(self.finding_claims)
        if report is not None:
            claimed_findings.update(report.finding_refs)
        if not claimed_findings <= findings:
            raise ContractViolation("EPISTEMIC_FINDING_NOT_COMMITTED")
        observation_refs = {
            *self.visible_observation_refs, *self.context.spans.values(),
            *self.context.evidence.values(),
        }
        if any(tx.observation(case_id, ref) is None for ref in observation_refs):
            raise ContractViolation("EPISTEMIC_OBSERVATION_NOT_COMMITTED")
        for row in self.records:
            if row.argument and row.argument.subject_revision is not None and (
                row.argument.subject_revision > row.case_revision
                or row.argument.coverage != "PREMISE_ONLY"
            ):
                raise ContractViolation(f"EPISTEMIC_SUBJECT_BINDING_MISMATCH: {row.assessment_id}")
            if row.argument is not None and row.argument.coverage == "FULL_MECHANISM":
                goal = assignment.goal
                if (
                    goal.verification_scope != "FULL_MECHANISM" or not row.direct_goal_answer
                    or row.argument.subject_ref != goal.mechanism_subject
                    or row.argument.mechanism_revision != goal.mechanism_revision
                    or self.hypothesis_revisions.get(row.argument.subject_ref) != goal.mechanism_revision
                    or row.proposal.statement != goal.proposition
                ):
                    raise ContractViolation(f"EPISTEMIC_MECHANISM_BINDING_MISMATCH: {row.assessment_id}")
            if (
                (row.case_id, row.goal_id, row.assignment_ref, row.producer_ref)
                != (case_id, assignment.goal.goal_id, assignment.assignment_ref,
                    assignment.assignment_ref)
                or row.previous_assessment_ref is not None
                and row.previous_assessment_ref not in record_ids
                or not set(row.proposal.evidence_refs) <= evidence
                or not set(row.proposal.finding_refs) <= findings
                or any(tx.span(case_id, ref) is None for ref in (
                    *row.proposal.span_refs, *row.grounding_span_refs,
                ))
            ):
                raise ContractViolation(f"EPISTEMIC_UNCOMMITTED_BASIS: {row.assessment_id}")
        result = report.agent_assessment if report is not None else None
        if result is not None and (
            set(result.basis_assessment_refs + result.applicable_assessment_refs
                + result.plan_assessment_refs) - record_ids
        ):
            raise ContractViolation("EPISTEMIC_AGGREGATION_BASIS_NOT_COMMITTED")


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
