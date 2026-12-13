"""Commit a staged cognition change for the actual invocation in one transaction."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING

from anthill.reasoning.records import Producer
from anthill.contracts.errors import ContractViolation
from anthill.evidence.records import EvidenceRecord
from anthill.evidence.observation_records import ObservationRecord
from anthill.evidence.decision_basis import evidence_version
from anthill.evidence.references import ReferenceIssue, evidence_pin
from anthill.host.diagnosis_session import DiagnosisSession
from anthill.infrastructure.storage.sqlite_store import DomainTransaction
from anthill.reasoning.cognition import (
    CognitionUpdate,
    HypothesisReport,
    Material,
    cognition_request_digest,
    stage_cognition,
)
from anthill.reasoning.versions import canonical_ref
from anthill.topology.query import TopologySelection
from anthill.topology.versions import topology_ref, topology_version

if TYPE_CHECKING:
    from anthill.host.evidence_execution import EvidenceAccess


def cognition_material_pin(
    session: DiagnosisSession, ref: str, field: str, *, delivered: bool, access: EvidenceAccess | None,
    relations: Callable[[], TopologySelection], permitted: Callable[[ObservationRecord], bool],
    bind_version: Callable[[str, str, int | str, str], str], resolve: Callable[[str, str, bool], EvidenceRecord],
) -> str:
    """Resolve references using this grant, never another role's delivery history."""
    if topology_ref(ref):
        basis = relations().citation_basis().get(canonical_ref(ref))
        if basis is None:
            raise ReferenceIssue("STRUCTURE", "NOT_CURRENT_OR_DELIVERED", field, ref)
        stamp = topology_version(basis)
        if delivered:
            bind_version(ref, field, stamp, "STRUCTURE")
        return stamp
    if ref.startswith("receipt:"):
        if access is None:
            raise ReferenceIssue("EVIDENCE_RECEIPT", "OUTSIDE_SCOPE", field, ref)
        if delivered and not access.confirmed_stdout_receipt(ref):
            raise ReferenceIssue("EVIDENCE_RECEIPT", "NOT_DELIVERED", field, ref)
        observation = access.topology_raw_observation(ref)
        if observation is None or not any(
            row.observation_id == observation and permitted(row)
            for row in session.committed_observations
        ):
            raise ReferenceIssue("EVIDENCE_RECEIPT", "STALE", field, ref)
        return ref
    if ref.startswith("span:"):
        if access is None:
            raise ReferenceIssue("EVIDENCE_SPAN", "OUTSIDE_SCOPE", field, ref)
        _, source = access.resolve_span(ref, field, delivered=delivered)
        if not permitted(source):
            raise ReferenceIssue("EVIDENCE_SPAN", "OUTSIDE_SCOPE", field, ref)
        return ref
    # Resolve authority first. A raw-cli record locates a capture, and can never
    # itself pin an excerpt in the cognition graph.
    candidate = session.ledger.get(ref)
    raw = candidate is not None and candidate.fact.get("kind") == "raw_cli"
    row = resolve(ref, field, delivered and not raw)
    if row.fact.get("kind") == "raw_cli":
        if access is not None:
            raise access.raw_cognition_issue(row.observation_id, field, ref, delivered=delivered)
        raise ReferenceIssue("EVIDENCE", "QUOTE_REQUIRED", field, ref)
    return evidence_pin(row)

def commit_cognition(
    session: DiagnosisSession,
    action: CognitionUpdate,
    *,
    producer: Producer,
    tool_call: tuple[str, str],
    revision: int,
    resolve_material: Material,
    current_material: Material,
    bind_version: Callable[[str, str, int, str], str],
    validate_transaction: Callable[[DomainTransaction], None],
    assigned_hypotheses: Mapping[str, int] | None = None,
    resolve_report: HypothesisReport | None = None,
    evidence_access: EvidenceAccess | None = None,
) -> tuple[bool, dict[str, str]]:
    for event in reversed(session.trace.events):
        if event["kind"] != "cognition_committed":
            continue
        payload = event["payload"]
        if (payload["invocation"], payload["tool_call_id"]) == tool_call:
            if payload["request_digest"] != cognition_request_digest(action) or payload[
                "producer"
            ] != producer.model_dump(mode="json"):
                raise ContractViolation("COGNITION_TOOL_CALL_CONFLICT")
            return False, dict(payload["local_refs"])
    commit, staged = stage_cognition(
        session.epistemic,
        action,
        producer=producer,
        tool_call=tool_call,
        revision=revision,
        task=session.case.task,
        devices=session.inventory.devices,
        resolve_material=resolve_material,
        current_material=current_material,
        bind_version=bind_version,
        assigned_hypotheses=assigned_hypotheses,
        resolve_report=resolve_report,
        citation_receipts=evidence_access.citation_receipts if evidence_access else None,
    )
    if (
        all(
            staged.hypothesis(row.ref) == session.epistemic.hypothesis(row.ref)
            for row in commit.hypotheses
        )
        and staged.claims == session.epistemic.claims
        and staged.claim_evaluations == session.epistemic.claim_evaluations
        and staged.relations == session.epistemic.relations
        and staged.hypothesis_evaluation_basis == session.epistemic.hypothesis_evaluation_basis
    ):
        return False, commit.local_refs

    material = {
        pin.ref
        for pin in (
            *(row.source for row in commit.relations),
            *(pin for row in commit.evaluations for pin in row.basis),
            *(pin for basis in commit.hypothesis_evaluation_basis.values() for pin in basis),
        )
    }

    def persist(tx: DomainTransaction) -> None:
        validate_transaction(tx)
        session.require_current_read_context(tx, tuple(sorted(ref for ref in material if ref.startswith("ev:"))))

    session.trace.append("cognition_committed", commit.model_dump(mode="json"), commit=persist)
    session.epistemic = staged
    session.known_hypotheses.update(row.ref for row in commit.hypotheses)
    if evidence_access is not None:
        evidence_access.note_committed_references(material)
    return True, commit.local_refs


def require_response_snapshot(
    session: DiagnosisSession, snapshot: tuple[int, int, str] | None,
    tx: DomainTransaction | None = None, *, check_evidence: bool = True,
) -> None:
    """Keep pre-execution checks separate from the commit transaction's authoritative check."""
    if tx is None:
        session.require_current_model_context()
    else:
        if tx.get(session.case.case_id) != session.case:
            raise ContractViolation("MODEL_CASE_CONTEXT_CHANGED")
        session.require_current_read_context(tx, ())
    if snapshot is None or snapshot[:2] != (session.case.revision, session.scope.revision):
        raise ContractViolation("REASONING_CONTEXT_CHANGED")
    if check_evidence:
        case_id = session.case.case_id
        ledger = tx.evidence(case_id) if tx is not None else session.ledger.active_for_case(case_id)
        if snapshot[2] != evidence_version(session.epochs, ledger):
            raise ContractViolation("REASONING_CONTEXT_CHANGED")


def reasoning_rejection(
    session: DiagnosisSession, exc: ContractViolation, revision: int, tool_call: tuple[str, str], *,
    extra: dict | None = None,
) -> dict:
    reason = str(exc)
    if reason in {"MODEL_CASE_CONTEXT_CHANGED", "TOPOLOGY_CONTEXT_CHANGED"}:
        session.decision_conflict = True
    changed = reason.endswith(("_CHANGED", "_UNSYNCHRONIZED"))
    issue = {
        "stage": "HOST_ADMISSION", "code": reason.partition(":")[0], "reason": reason,
        **({"responsibility": "HOST", "reason": reason + ". Host snapshot changed. Editing parameters cannot restore it."}
           if changed else {}),
        **(exc.feedback() if isinstance(exc, ReferenceIssue) else {}),
        **(extra or {}),
    }
    session.trace.append("diagnosis_turn_rejected", {
        "diagnosis_revision": revision, "invocation": tool_call[0], "tool_call_id": tool_call[1],
        "reason": reason, "admission_issue": issue,
    })
    return issue
