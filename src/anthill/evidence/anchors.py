"""Verify a configuration citation against the exact archive and delivered byte ranges."""

from collections.abc import Callable
from hashlib import sha256

from anthill.contracts.diagnosis import FaultAnchorBinding, ResponseAnchor
from anthill.contracts.enums import ObservationStatus
from anthill.contracts.errors import ContractViolation
from anthill.contracts.evidence_access import EvidenceSpan
from anthill.contracts.observations import ObservationRecord
from anthill.evidence.references import ReferenceIssue
from anthill.network.config_scope import captured_config_view, require_absent_entry


def bind_missing_entry(
    anchor: ResponseAnchor, binding: FaultAnchorBinding, source: ObservationRecord, field: str, *,
    config_epoch: str | None, access, read_capture: Callable,
):
    """Check explicit negative existence using only the source bound to this response."""
    def issue(code, attr, guidance):
        return ReferenceIssue("CONFIGURATION_ANCHOR", code, f"{field}.{attr}",
                              anchor.evidence, guidance=guidance)

    span = binding.span
    stdout = [ref for ref in source.raw_output_refs if ref.stream == "stdout"]
    capture = captured_config_view(source)
    if (
        not config_epoch
        or source.payload.get("config_epoch") != config_epoch
    ):
        raise issue("STALE", "evidence", "Cite configuration from the proven current epoch.")
    if (
        capture is None or span is None or span.stream != "stdout"
        or len(stdout) != 1 or source.status is not ObservationStatus.SUCCEEDED
        or source.truncated or source.error_code or not binding.citation_receipt_ids
        or stdout[0].capture_complete is not True or stdout[0].truncated
        or stdout[0].captured_bytes <= 0
    ):
        raise issue("SCOPE_INCOMPLETE", "evidence",
                    "Cite one confirmed-delivered, complete stdout of a supported unfiltered "
                    "configuration view. An excerpt, empty result or failed capture is not enough.")
    blob = stdout[0]
    if span.start_byte == 0 and span.end_byte == blob.captured_bytes:
        receipts = binding.citation_receipt_ids
    else:
        receipts = access.complete_stdout_receipts(source, blob) if access else ()
    if not receipts:
        raise issue("SCOPE_INCOMPLETE", "evidence",
                    "Confirmed spans leave gaps in this stdout. Complete its coverage before claiming absence.")
    data = read_capture(blob.digest, blob.captured_bytes)
    if span.blob_digest != blob.digest or sha256(data[span.start_byte:span.end_byte]).hexdigest() != span.slice_digest:
        raise ContractViolation("DECISION_ANCHOR_ARCHIVE_INTEGRITY")
    for identity in receipts:
        receipt = access.receipts[identity]
        if sha256(data[receipt.start:receipt.end]).hexdigest() != receipt.slice_digest:
            raise ContractViolation("DECISION_ANCHOR_ARCHIVE_INTEGRITY")
    scope, interface = require_absent_entry(data, anchor, capture, issue)
    return scope, interface, receipts


def cited_lines(span: EvidenceSpan, read_window: Callable) -> list[str]:
    """Exclude partial lines on both sides of the delivered slice."""
    window = read_window(span.start_byte, span.end_byte)
    assert window.ref is not None
    if sha256(window.data).hexdigest() != span.slice_digest:
        raise ContractViolation("DECISION_ANCHOR_ARCHIVE_INTEGRITY")
    lines = window.data.decode("utf-8", errors="replace").splitlines()
    if span.start_byte:
        prefix = read_window(span.start_byte - 1, span.start_byte)
        if prefix.data != b"\n":
            lines = lines[1:]
    if not window.data.endswith(b"\n") and (
        span.end_byte < window.ref.captured_bytes or window.ref.truncated
    ):
        lines = lines[:-1]
    return lines
