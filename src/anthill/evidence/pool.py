"""Immutable, case-local anchors stored in the existing SQLite transaction."""

from hashlib import sha256
from typing import Self

from pydantic import Field, model_validator

from anthill.contracts.base import StrictModel
from anthill.contracts.errors import ContractViolation
from anthill.evidence.observations import OutputStream, RawOutputRef
from anthill.evidence.raw_outputs import MAX_WINDOW_BYTES


class EvidenceSpan(StrictModel):
    """Coordinates of an exact retained slice or a previously delivered raw window."""

    span_id: str = Field(pattern=r"^E[1-9][0-9]*$")
    observation_id: str = Field(pattern=r"^O[1-9][0-9]*$")
    stream: OutputStream
    start_byte: int = Field(ge=0)
    end_byte: int = Field(gt=0)
    blob_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    slice_digest: str = Field(pattern=r"^[0-9a-f]{64}$")

    def overlaps(self, other: "EvidenceSpan") -> bool:
        """Compare spans within one case; spans do not carry a case identifier."""
        return (
            self.observation_id == other.observation_id
            and self.stream == other.stream
            and self.blob_digest == other.blob_digest
            and self.start_byte < other.end_byte
            and other.start_byte < self.end_byte
        )

    @model_validator(mode="after")
    def check_span(self) -> Self:
        # Each anchor represents one verifiable archive window.
        if not 0 < self.end_byte - self.start_byte <= MAX_WINDOW_BYTES:
            raise ValueError("invalid evidence span byte range")
        return self


def register_span(
    tx, case_id: str, observation_id: str, raw: RawOutputRef, start: int, data: bytes
) -> EvidenceSpan:
    """Register a verified archive window under the writer transaction, never a receipt."""
    source = tx.observation(case_id, observation_id)
    if (
        source is None
        or not source.usable_stdout
        or source.case_id != case_id
        or raw not in source.raw_output_refs
        or raw.stream != "stdout"
        or not 0 < len(data) <= MAX_WINDOW_BYTES
        or start < 0
        or start + len(data) > raw.captured_bytes
    ):
        raise ContractViolation("EVIDENCE_SPAN_INVALID")
    end = start + len(data)
    digest = sha256(data).hexdigest()
    for span in tx.observation_spans(case_id, observation_id):
        if (span.stream, span.start_byte, span.end_byte) == (raw.stream, start, end):
            if span.blob_digest != raw.digest or span.slice_digest != digest:
                raise ContractViolation("SPAN_CONTENT_CONFLICT")
            return span
    # Revalidate before insertion, including partial windows from external reads.
    if start == 0 and end == raw.captured_bytes:
        valid = digest == raw.digest
    else:
        valid = (
            tx.raw_outputs(case_id).read_range(raw.digest, raw.captured_bytes, start, end).data
            == data
        )
    if not valid:
        raise ContractViolation("EVIDENCE_ARCHIVE_INTEGRITY")
    span = EvidenceSpan(
        span_id=tx.next_span_id(case_id),
        observation_id=observation_id,
        stream=raw.stream,
        start_byte=start,
        end_byte=end,
        blob_digest=raw.digest,
        slice_digest=digest,
    )
    tx.retain_span(case_id, span)
    return span
