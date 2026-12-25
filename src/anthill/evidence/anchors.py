"""Exact byte-window checks for archive reads and history replay."""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from typing import TYPE_CHECKING

from anthill.contracts.errors import ContractViolation
from anthill.evidence.observations import ObservationRecord, RawOutputRef

if TYPE_CHECKING:
    from anthill.evidence.pool import EvidenceSpan


@dataclass(frozen=True, slots=True)
class RawOutputWindow:
    start_byte: int
    data: bytes
    scanned_bytes: int
    start_line: int | None = None
    observation_id: str | None = None
    ref: RawOutputRef | None = None
    selection_end_byte: int | None = None
    next_window_end_byte: int | None = None

    @property
    def end_byte(self) -> int:
        return self.start_byte + len(self.data)

    @property
    def text(self) -> str:
        return self.data.decode("utf-8", errors="replace")


def line_bounds(raw: RawOutputRef, data: bytes, start_line: int, end_line: int) -> tuple[int, int]:
    """Resolve a 1-based inclusive LF line range from authenticated archive bytes."""
    if (
        len(data) != raw.captured_bytes
        or sha256(data).hexdigest() != raw.digest
        or type(start_line) is not int or type(end_line) is not int
        or start_line < 1 or end_line < start_line
    ):
        raise ContractViolation("EVIDENCE_ARCHIVE_INTEGRITY")
    total = data.count(b"\n") + int(bool(data) and not data.endswith(b"\n"))
    if total != raw.total_lines or end_line > total:
        raise ContractViolation("EVIDENCE_ARCHIVE_INTEGRITY")
    start = 0
    for _ in range(start_line - 1):
        start = data.index(b"\n", start) + 1
    end = start
    for _ in range(end_line - start_line + 1):
        newline = data.find(b"\n", end)
        end = len(data) if newline < 0 else newline + 1
    return start, end


def capture_for(source: ObservationRecord, span: EvidenceSpan):
    raw = next((r for r in source.outputs if r.stream == span.stream), None)
    if (
        source.observation_id != span.observation_id
        or raw is None
        or span.start_line < 1
        or span.end_line < span.start_line
        or span.end_line > raw.total_lines
    ):
        raise ContractViolation("EVIDENCE_ARCHIVE_UNAVAILABLE")
    return raw


def span_bytes(archive, raw, span, *, read_capture=None):
    """Slice a capture obtained by an authorized, budgeted reader."""
    if raw.stream != span.stream or span.end_line > raw.total_lines:
        raise ContractViolation("EVIDENCE_ARCHIVE_INTEGRITY")
    if read_capture is None:
        raise ContractViolation("EVIDENCE_BUDGETED_READ_REQUIRED")
    data = read_capture(raw.digest, raw.captured_bytes)
    start, end = line_bounds(raw, data, span.start_line, span.end_line)
    return data[start:end]


def verify_slice(
    source: ObservationRecord, raw: RawOutputRef, span: EvidenceSpan, data: bytes,
    *, capture: bytes | None = None,
) -> None:
    """Verify a slice against its authenticated complete capture, never by shape alone."""
    if capture is None or capture_for(source, span) != raw:
        raise ContractViolation("EVIDENCE_ARCHIVE_INTEGRITY")
    start, end = line_bounds(raw, capture, span.start_line, span.end_line)
    if capture[start:end] != data:
        raise ContractViolation("EVIDENCE_ARCHIVE_INTEGRITY")


def substantive_text(text: str) -> bool:
    return any(not char.isspace() and char not in '[]{},:"' for char in text)


def window_ref(oid, start, end):
    """Private read receipt identity. Never a citation or a pool entry."""
    return f"window:{oid}:{start}:{end}"


def stdout_source(tx, case_id, ref):
    """Resolve a case-local span and its original observation before access checks."""
    span = tx.span(case_id, ref)
    if not span or span.stream != "stdout" or span.span_id != ref:
        raise ContractViolation("EVIDENCE_SPAN_INVALID")
    source = tx.observation(case_id, span.observation_id)
    if source is None or source.case_id != case_id or source.observation_id != span.observation_id:
        raise ContractViolation("EVIDENCE_SOURCE_UNAVAILABLE")
    return source, span


def verify_source(tx, case_id, source, span, *, verify_archive, read_capture):
    """Check capture coordinates and bytes only after Host authorization."""
    raw = capture_for(source, span)
    if verify_archive:
        if read_capture is None:
            raise ContractViolation("EVIDENCE_BUDGETED_READ_REQUIRED")
        capture = read_capture(raw.digest, raw.captured_bytes)
        start, end = line_bounds(raw, capture, span.start_line, span.end_line)
        verify_slice(source, raw, span, capture[start:end], capture=capture)


def observation_citation(tx, case_id, observation, delivered, resolve):
    """Bind exactly one delivered source; do not infer a range or grant a receipt."""
    candidates = {
        pin
        for pin in delivered
        if pin.startswith("E")
        and (span := tx.span(case_id, pin))
        and span.observation_id == observation
    }
    lawful = {pin for pin in candidates if resolve(pin) == pin}
    return next(iter(lawful)) if len(lawful) == 1 else None
