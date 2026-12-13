"""Commit a staged cognition change for the actual invocation in one transaction."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING

from anthill.contracts.cognition import Producer
from anthill.contracts.errors import ContractViolation
from anthill.host.diagnosis_session import DiagnosisSession
from anthill.infrastructure.storage.sqlite_store import DomainTransaction
from anthill.reasoning.cognition import (
    CognitionUpdate, HypothesisReport, Material, cognition_request_digest, stage_cognition,
)

if TYPE_CHECKING:
    from anthill.case.evidence_access import EvidenceAccess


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
