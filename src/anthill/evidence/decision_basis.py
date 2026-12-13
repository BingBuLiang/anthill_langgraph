"""Bind exact, delivered evidence without attributing an earlier producer's receipt to a viewer."""

from collections.abc import Callable, Iterable
from hashlib import sha256
from json import dumps

from anthill.contracts.context_pack import ContextEpochs
from anthill.contracts.diagnosis import (
    FaultAnchorBinding,
)
from anthill.contracts.evidence import EvidenceRecord
from anthill.contracts.evidence_access import EvidenceSpan
from anthill.contracts.observations import ObservationRecord
from anthill.evidence.references import ReferenceIssue, evidence_pin


def evidence_version(
    epochs: ContextEpochs,
    evidence: Iterable[EvidenceRecord],
) -> str:
    snapshot = (
        epochs.model_dump(mode="json"),
        sorted((row.evidence_id, row.version.model_dump_json()) for row in evidence),
    )
    return "sha256:" + sha256(dumps(snapshot, sort_keys=True).encode()).hexdigest()


def bind_source(
    row: EvidenceRecord, source: ObservationRecord, span: EvidenceSpan | None = None,
) -> FaultAnchorBinding:
    return FaultAnchorBinding(
        evidence_id=row.evidence_id,
        observation_id=source.observation_id,
        subject_key=row.subject_key,
        origin=row.origin,
        operation=source.operation,
        version=row.version,
        config_path=row.source_span,
        source_config_digest=row.source_config_digest,
        stdout_digest=next((ref.digest for ref in source.raw_output_refs
                            if ref.stream == "stdout"), None),
        span=span,
    )


def bind_material(
    ref: str, version: str | int | None, cited_receipts: tuple[str, ...], field: str, *,
    observations: dict[str, ObservationRecord], events: Callable, access, permits: Callable,
    resolve_evidence: Callable, material: Callable,
) -> tuple[str, FaultAnchorBinding, tuple[str, ...]]:
    direct = version is None
    retained_from = None
    if not direct and ref.startswith("receipt:") and ref == version:
        window = next((
            event["payload"] for event in events()
            if event["kind"] == "evidence_window_delivered"
            and event["payload"].get("substantive") is True
            and ref == f"receipt:{event['payload'].get('receipt_id')}"
        ), {})
        if not (span_ref := window.get("evidence_ref")):
            raise ReferenceIssue("EVIDENCE_RECEIPT", "STALE", field, ref)
        retained_from = window
        ref = version = span_ref
    if ref.startswith("span:") and access is not None:
        span, source = access.resolve_span(ref, field, delivered=direct)
        if not permits(source):
            raise ReferenceIssue("EVIDENCE_SPAN", "OUTSIDE_SCOPE", field, ref)
        if not direct and version != span.span_id:
            raise ReferenceIssue("EVIDENCE_SPAN", "STALE", field, ref)
        row = resolve_evidence(
            f"ev:{source.observation_id}:raw-cli", field, require_delivery=False,
        )
        if retained_from:
            span = span.model_copy(update={
                "retained_by": retained_from["actor"], "receipt_id": retained_from["receipt_id"],
            })
        binding = bind_source(row, source, span)
        if direct:
            cited_receipts = access.span_citation_receipts(span, source)
            if not cited_receipts:
                raise ReferenceIssue("EVIDENCE_SPAN", "NOT_DELIVERED", field, ref)
        elif retained_from and not cited_receipts:
            cited_receipts = (retained_from["receipt_id"],)
        source_key = span.span_id
    elif ref.startswith("ev:"):
        row = resolve_evidence(ref, field, strict_epochs=True, require_delivery=direct)
        if row.fact.get("kind") == "raw_cli":
            material(ref, field, delivered=direct)
            raise ReferenceIssue("EVIDENCE", "QUOTE_REQUIRED", field, ref)
        if not row.fact:
            raise ReferenceIssue("EVIDENCE", "WRONG_TYPE", field, ref)
        if not direct and evidence_pin(row) != version:
            raise ReferenceIssue("EVIDENCE", "STALE", field, ref)
        binding = bind_source(row, observations[row.observation_id])
        source_key = ref
    else:
        guidance = (
            "Put adopted REPORT: IDs in selected[].reports for complete or reports for partial. "
            "Use span:, substantive ev:, or claim: in basis."
            if ref.startswith("REPORT:") else None
        )
        raise ReferenceIssue("DIAGNOSIS_BASIS", "WRONG_TYPE", field, ref, guidance=guidance)
    return source_key, binding, cited_receipts
