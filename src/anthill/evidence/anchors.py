"""Exact byte-window checks for archive reads and history replay."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from typing import TYPE_CHECKING

from anthill.contracts.errors import ContractViolation
from anthill.evidence.observations import ObservationRecord, RawOutputRef
from anthill.evidence.read_reuse import observation_fresh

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


def capture_for(source: ObservationRecord, span: EvidenceSpan):
    raw = next((r for r in source.raw_output_refs if r.stream == span.stream), None)
    if (
        source.observation_id != span.observation_id
        or source.raw_archive_status != "AVAILABLE"
        or raw is None
        or raw.digest != span.blob_digest
        or span.end_byte > raw.captured_bytes
    ):
        raise ContractViolation("EVIDENCE_ARCHIVE_UNAVAILABLE")
    return raw


def verify_slice(
    source: ObservationRecord, raw: RawOutputRef, span: EvidenceSpan, data: bytes
) -> None:
    """Recompute both the slice digest and the metadata from the authenticated capture."""
    if span != span.from_capture(span.span_id, source, raw, span.start_byte, data):
        raise ContractViolation("EVIDENCE_ARCHIVE_INTEGRITY")


def substantive_text(text: str) -> bool:
    return any(not char.isspace() and char not in '[]{},:"' for char in text)


def verified_restore(tx, case_id, result, material):
    """Bind cached text to its exact current archive slice before any projection."""
    pin = result.get("material_ref")
    if not pin or material(tx, case_id, pin) != pin:
        return None
    span = tx.span(case_id, pin)
    if not span or (
        span.observation_id != result.get("observation_id")
        or span.stream != result.get("stream")
        or span.start_byte != result.get("start_byte")
        or span.end_byte != result.get("end_byte")
        or span.blob_digest != result.get("_archive_digest")
        or not isinstance(result.get("text"), str)
        or sha256(result["text"].encode()).hexdigest() != span.slice_digest
    ):
        raise ContractViolation("ARCHIVE_SOURCE_CHANGED")
    return span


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
    """Check freshness, capture coordinates and bytes only after Host authorization."""
    if not observation_fresh(source, datetime.now(UTC)):
        raise ContractViolation("EVIDENCE_OBSERVATION_EXPIRED")
    raw = capture_for(source, span)
    if verify_archive:
        if read_capture is None:
            archive = tx.raw_outputs(case_id)
            data = archive.read_range(
                raw.digest, raw.captured_bytes, span.start_byte, span.end_byte
            ).data
        else:
            data = read_capture(raw.digest, raw.captured_bytes)[span.start_byte:span.end_byte]
        verify_slice(source, raw, span, data)


def observation_citation(tx, case_id, observation, delivered, resolve):
    """Bind exactly one current source; do not infer a range or grant a receipt."""
    candidates = {
        pin
        for pin in delivered
        if pin.startswith("E")
        and (span := tx.span(case_id, pin))
        and span.observation_id == observation
    }
    lawful = {pin for pin in candidates if resolve(pin) == pin}
    return next(iter(lawful)) if len(lawful) == 1 else None
