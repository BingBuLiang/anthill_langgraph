"""Verify all claimed report material against the committed journal and evidence."""

from anthill.communication.messages import VerificationReport
from anthill.contracts.errors import ContractViolation
from anthill.infrastructure.storage.sqlite_store import DomainTransaction


def validate_report_material(
    tx: DomainTransaction, report: VerificationReport, events: tuple[dict, ...],
) -> None:
    from anthill.evidence.references import evidence_pin
    from anthill.topology.versions import topology_ref

    case_id = report.case_id
    receipts = {
        f"receipt:{event['payload']['receipt_id']}": event["payload"]
        for event in events if event["kind"] == "evidence_window_delivered"
        and event["payload"].get("actor") == report.assignment_ref
        and event["payload"].get("substantive") is True
    }
    material_refs = {pin.ref for pin in report.material}
    if not (
        report.claim_sources.keys() <= {pin.ref for pin in report.claims}
        and all(set(refs) <= material_refs for refs in report.claim_sources.values())
        and report.material_receipts.keys() <= material_refs
        and all(f"receipt:{identity}" in receipts for ids in report.material_receipts.values()
                for identity in ids)
    ):
        raise ContractViolation("EPISTEMIC_REPORT_PROVENANCE_MISMATCH")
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
                own_window = next(
                    (row for row in receipts.values() if row.get("evidence_ref") == ref), None,
                )
                span = tx.span(case_id, ref) if own_window is None else None
                origin = (
                    own_window["observation_id"] if own_window is not None
                    else span.observation_id if span is not None else None
                )
            if (
                origin is None or tx.observation(case_id, origin) is None
                or tx.invalidations(case_id, f"ev:{origin}:raw-cli")
            ):
                raise ContractViolation(f"EPISTEMIC_REPORT_MATERIAL_UNAVAILABLE: {ref}")
            continue
        row = evidence.get(ref)
        if row is None or evidence_pin(row) != material.version:
            raise ContractViolation(f"EPISTEMIC_REPORT_MATERIAL_UNAVAILABLE: {ref}")
