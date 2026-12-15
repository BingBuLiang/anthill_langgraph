"""Exact byte-window checks for archive reads and history replay."""

from dataclasses import dataclass
from hashlib import sha256

from anthill.contracts.errors import ContractViolation
from anthill.evidence.observations import ObservationRecord, RawOutputRef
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


def verify_slice(span: EvidenceSpan, data: bytes) -> None:
    if (
        len(data) != span.end_byte - span.start_byte
        or sha256(data).hexdigest() != span.slice_digest
    ):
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
