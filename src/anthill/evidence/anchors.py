"""Exact byte-window checks for archive reads and history replay."""

from __future__ import annotations

from dataclasses import dataclass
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


def substantive_text(text: str) -> bool:
    return any(not char.isspace() and char not in '[]{},:"' for char in text)


def window_ref(oid, start, end, stream="stdout"):
    """Private read receipt identity. Never a citation or a pool entry."""
    suffix = "" if stream == "stdout" else f":{stream}"
    return f"window:{oid}{suffix}:{start}:{end}"


def span_source(tx, case_id, ref):
    """Resolve a case-local span and its original observation before access checks."""
    span = tx.span(case_id, ref)
    if not span or span.span_id != ref:
        raise ContractViolation("EVIDENCE_SPAN_INVALID")
    source = tx.observation(case_id, span.observation_id)
    if source is None or source.case_id != case_id or source.observation_id != span.observation_id:
        raise ContractViolation("EVIDENCE_SOURCE_UNAVAILABLE")
    return source, span


def matches_binding(case_id, ref, binding, observation, span):
    """Compare a frozen Result audit binding with its immutable Case sources."""
    if (span is None or span.span_id != ref or span != binding.span
            or observation is None or observation.case_id != case_id
            or observation.command != binding.operation
            or observation.collected_at != binding.observed_at):
        return False
    try:
        capture_for(observation, span)
    except ContractViolation:
        return False
    return True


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
