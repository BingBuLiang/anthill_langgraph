"""Verify a configuration citation against the exact archive and delivered byte ranges."""

from collections.abc import Callable, Iterable
from hashlib import sha256

from anthill.contracts.diagnosis import FaultAnchorBinding, ResponseAnchor
from anthill.contracts.enums import ObservationStatus
from anthill.contracts.errors import ContractViolation
from anthill.contracts.evidence_access import EvidenceSpan
from anthill.contracts.observations import ObservationRecord
from anthill.evidence.references import ReferenceIssue
from anthill.network.config_scope import captured_config_view, require_absent_entry


def bind_missing_entry(
    anchor: ResponseAnchor,
    binding: FaultAnchorBinding,
    source: ObservationRecord,
    field: str,
    *,
    config_epoch: str | None,
    delivered_spans: Iterable[EvidenceSpan],
    read_capture: Callable,
):
    """Prove literal absence only from one eligible capture with full confirmed coverage."""

    def issue(code, attr, guidance):
        return ReferenceIssue(
            "CONFIGURATION_ANCHOR", code, f"{field}.{attr}", anchor.evidence, guidance=guidance
        )

    if not config_epoch or source.payload.get("config_epoch") != config_epoch:
        raise issue("STALE", "evidence", "Cite a capture from the proven current epoch.")
    capture = captured_config_view(source)
    stdout = [ref for ref in source.raw_output_refs if ref.stream == "stdout"]
    span = binding.span
    if (
        capture is None
        or span is None
        or span.stream != "stdout"
        or len(stdout) != 1
        or source.status is not ObservationStatus.SUCCEEDED
        or source.truncated
        or source.error_code
        or stdout[0].capture_complete is not True
        or stdout[0].truncated
        or stdout[0].captured_bytes <= 0
    ):
        raise issue(
            "SCOPE_INCOMPLETE", "evidence", "Cite a complete, untruncated configuration view."
        )
    blob = stdout[0]
    windows = sorted(
        (
            item
            for item in delivered_spans
            if item.observation_id == span.observation_id
            and item.stream == "stdout"
            and item.blob_digest == blob.digest
            and item.end_byte <= blob.captured_bytes
        ),
        key=lambda item: item.start_byte,
    )
    end = 0
    for item in windows:
        if item.start_byte > end:
            break
        end = max(end, item.end_byte)
    if end != blob.captured_bytes or span not in windows:
        raise issue("SCOPE_INCOMPLETE", "evidence", "Confirmed spans leave gaps in the source.")
    data = read_capture(blob.digest, blob.captured_bytes)
    if any(
        sha256(data[item.start_byte : item.end_byte]).hexdigest() != item.slice_digest
        for item in windows
    ):
        raise ContractViolation("DECISION_ANCHOR_ARCHIVE_INTEGRITY")
    return require_absent_entry(data, anchor, capture, issue)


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
