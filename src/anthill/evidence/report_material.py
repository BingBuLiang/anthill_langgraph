"""Verify all claimed report material against the committed journal and evidence."""

from collections.abc import Callable
from hashlib import sha256
from typing import Literal

from anthill.communication.messages import VerificationReport
from anthill.contracts.errors import ContractViolation, DomainError
from anthill.evidence.citations import merge_ranges
from anthill.evidence.references import evidence_pin
from anthill.infrastructure.storage.sqlite_store import DomainTransaction
from anthill.network.raw_outputs import MAX_WINDOW_BYTES
from anthill.network.route_projection import ROUTE_PROJECTION_KINDS, route_projection_version
from anthill.topology.versions import topology_ref


def _producer_receipts(report: VerificationReport, events: tuple[dict, ...]) -> dict[str, dict]:
    return {
        f"receipt:{event['payload']['receipt_id']}": event["payload"]
        for event in events if event["kind"] == "evidence_window_delivered"
        and event["payload"].get("actor") == report.assignment_ref
        and event["payload"].get("substantive") is True
    }


def validate_report_material(
    tx: DomainTransaction, report: VerificationReport, events: tuple[dict, ...],
) -> None:
    _validate_pins(tx, report, _producer_receipts(report, events))


def _validate_pins(tx: DomainTransaction, report: VerificationReport, receipts: dict[str, dict]) -> None:
    case_id = report.case_id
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


def producer_material_status(
    tx: DomainTransaction, report: VerificationReport, journal: tuple[dict, ...], *,
    producer_observation: Callable, read_range: Callable,
) -> Literal["CURRENT", "UNKNOWN", "OBSERVATION_EXPIRED", "MATERIAL_INVALIDATED"]:
    """Revalidate material for the original producer, without granting the viewer access."""
    case_id = report.case_id
    receipts = _producer_receipts(report, journal)
    by_evidence = {row.evidence_id: row for row in tx.evidence(case_id, include_invalid=True)}
    unresolved = False
    for pin in report.material:
        ref = pin.ref
        if topology_ref(ref):
            continue
        if ref.startswith(("receipt:", "span:")):
            if ref.startswith("receipt:"):
                window = receipts.get(ref)
            else:
                window = next(
                    (row for row in receipts.values() if row.get("evidence_ref") == ref), None,
                )
                if window is None and (span := tx.span(case_id, ref)) is not None:
                    coverage = [
                        (receipt["start_byte"], receipt["end_byte"])
                        for receipt_id in report.material_receipts.get(ref, ())
                        if (receipt := receipts.get(f"receipt:{receipt_id}")) is not None
                        and receipt["observation_id"] == span.observation_id
                        and receipt["stream"] == span.stream
                        and receipt["blob_digest"] == span.blob_digest
                    ]
                    if any(
                        start <= span.start_byte < span.end_byte <= end
                        for start, end in merge_ranges(coverage)
                    ):
                        window = span.model_dump(mode="json")
            if window is None or ref != pin.version or window["stream"] != "stdout":
                unresolved = True
                continue
            origin = window["observation_id"]
            if tx.invalidations(case_id, f"ev:{origin}:raw-cli"):
                return "MATERIAL_INVALIDATED"
            observation = tx.observation(case_id, origin)
            status = producer_observation(observation)
            if status == "OBSERVATION_EXPIRED":
                return status
            if status == "UNKNOWN":
                unresolved = True
                continue
            blob = next((row for row in observation.raw_output_refs
                         if row.stream == "stdout" and row.digest == window["blob_digest"]), None)
            start, end = window["start_byte"], window["end_byte"]
            if (
                blob is None or type(start) is not int or type(end) is not int
                or not 0 <= start < end <= blob.captured_bytes
                or end - start > MAX_WINDOW_BYTES
            ):
                unresolved = True
                continue
            try:
                data = read_range(
                    blob.digest, blob.captured_bytes, start, end,
                ).data
            except DomainError:
                unresolved = True
            else:
                unresolved |= sha256(data).hexdigest() != window["slice_digest"]
        else:
            if tx.invalidations(case_id, ref):
                return "MATERIAL_INVALIDATED"
            row = by_evidence.get(ref)
            if row is None or pin.version != evidence_pin(row):
                unresolved = True
                continue
            observation = tx.observation(case_id, row.observation_id)
            status = producer_observation(observation)
            if status == "OBSERVATION_EXPIRED":
                return status
            if status == "UNKNOWN":
                unresolved = True
                continue
            if row.fact.get("kind") in ROUTE_PROJECTION_KINDS:
                if tx.invalidations(case_id, f"ev:{row.observation_id}:raw-cli"):
                    return "MATERIAL_INVALIDATED"
                blob = next((
                    raw for raw in observation.raw_output_refs
                    if raw.stream == "stdout" and raw.digest == row.fact.get("archive_digest")
                ), None)
                version = route_projection_version(observation)
                if (
                    blob is None or version is None
                    or ref != f"ev:{observation.observation_id}:{version}:{blob.digest}"
                ):
                    unresolved = True
                    continue
                try:
                    read_range(
                        blob.digest, blob.captured_bytes, 0, 0,
                    )
                except DomainError:
                    unresolved = True
    _validate_pins(tx, report, receipts)
    return "UNKNOWN" if unresolved else "CURRENT"
