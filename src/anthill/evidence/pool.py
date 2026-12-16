"""Immutable, case-local anchors stored in the existing SQLite transaction."""

from enum import StrEnum
from hashlib import sha256
from typing import Self

from pydantic import Field, model_validator

from anthill.contracts.base import StrictModel
from anthill.contracts.errors import ContractViolation
from anthill.evidence.capture import capture_matches_request, is_configuration_source
from anthill.evidence.coverage import (
    Coverage,
    CoverageCompleteness,
    complete_configuration_coverage,
)
from anthill.evidence.observations import (
    ObservationRecord,
    OutputStream,
    RawOutputRef,
    VersionAnchor,
)
from anthill.evidence.raw_outputs import MAX_CAPTURE_BYTES


class EvidenceOrigin(StrEnum):
    EXPLICIT_CONFIG = "EXPLICIT_CONFIG"
    OBSERVED_STATE = "OBSERVED_STATE"
    UNKNOWN = "UNKNOWN"


class EvidenceSpan(StrictModel):
    """Immutable collection metadata and byte coordinates of an archived window."""

    span_id: str = Field(pattern=r"^E[1-9][0-9]*$")
    observation_id: str = Field(pattern=r"^O[1-9][0-9]*$")
    device: str = Field(min_length=1)
    command: str = Field(min_length=1)
    origin: EvidenceOrigin
    stream: OutputStream
    start_byte: int = Field(ge=0)
    end_byte: int = Field(gt=0)
    blob_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    slice_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    captured_bytes: int = Field(gt=0)
    capture_complete: bool | None
    truncated: bool
    coverage: Coverage
    version: VersionAnchor
    initiator: str | None = Field(min_length=1)
    executor: str | None = Field(min_length=1)
    task_ref: str | None = Field(default=None, min_length=1)

    @classmethod
    def from_capture(
        cls, span_id: str, source: ObservationRecord, raw: RawOutputRef, start: int, data: bytes
    ) -> Self:
        if (
            not source.usable_stdout
            or not capture_matches_request(source)
            or raw not in source.raw_output_refs
            or raw.stream != "stdout"
            or not 0 < len(data) <= MAX_CAPTURE_BYTES
            or start < 0
            or start + len(data) > raw.captured_bytes
        ):
            raise ContractViolation("EVIDENCE_SPAN_INVALID")
        origin = EvidenceOrigin.UNKNOWN
        if is_configuration_source(source):
            origin = EvidenceOrigin.EXPLICIT_CONFIG
        elif source.payload.get("source") == "CTBENCH_STATIC_REPLAY":
            origin = EvidenceOrigin.OBSERVED_STATE

        whole = start == 0 and len(data) == raw.captured_bytes
        completeness = CoverageCompleteness.UNKNOWN
        if raw.truncated or source.truncated or raw.capture_complete is False or not whole:
            completeness = CoverageCompleteness.PARTIAL
        span = cls(
            span_id=span_id,
            observation_id=source.observation_id,
            device=source.device,
            command=source.request.command,
            origin=origin,
            stream=raw.stream,
            start_byte=start,
            end_byte=start + len(data),
            blob_digest=raw.digest,
            slice_digest=sha256(data).hexdigest(),
            captured_bytes=raw.captured_bytes,
            capture_complete=raw.capture_complete,
            truncated=raw.truncated,
            version=source.version,
            coverage=Coverage(
                domain=f"cli:{source.device}:{source.observation_id}", completeness=completeness
            ),
            initiator=source.initiator,
            executor=source.executor,
            task_ref=source.task_ref,
        )
        if (
            whole
            and origin == EvidenceOrigin.EXPLICIT_CONFIG
            and complete_configuration_coverage(
                source, (span,), span.version.config_epoch, lambda *_: data
            )
        ):
            coverage = span.coverage.model_copy(
                update={"completeness": CoverageCompleteness.COMPLETE}
            )
            return span.model_copy(update={"coverage": coverage})
        return span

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
        if not 0 < self.end_byte - self.start_byte <= MAX_CAPTURE_BYTES:
            raise ValueError("invalid evidence span byte range")
        if self.end_byte > self.captured_bytes or (self.truncated and self.capture_complete):
            raise ValueError("inconsistent evidence capture")
        return self


def register_span(
    tx, case_id: str, observation_id: str, raw: RawOutputRef, start: int, data: bytes
) -> EvidenceSpan:
    """Register a verified archive window under the writer transaction, never a receipt."""
    source = tx.observation(case_id, observation_id)
    if source is None or source.case_id != case_id or source.observation_id != observation_id:
        raise ContractViolation("EVIDENCE_SPAN_INVALID")
    end = start + len(data)
    # Case observations are immutable. Coordinates locate a candidate, never prove
    # equality. retain_span checks every field (version, provenance, coverage and
    # digests) against the reconstructed candidate before it returns an existing ID.
    for span in tx.observation_spans(case_id, observation_id):
        if (span.stream, span.start_byte, span.end_byte) == (raw.stream, start, end):
            span_id = span.span_id
            break
    else:
        span_id = tx.next_span_id(case_id)
    candidate = EvidenceSpan.from_capture(span_id, source, raw, start, data)
    retained, _ = tx.retain_span(case_id, candidate)
    return retained
