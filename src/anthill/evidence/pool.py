"""Immutable, case-local anchors stored in the existing SQLite transaction."""

from enum import StrEnum
from typing import Self

from pydantic import Field, model_validator

from anthill.contracts.base import StrictModel
from anthill.contracts.errors import ContractViolation
from anthill.evidence.anchors import line_bounds
from anthill.evidence.observations import OutputStream, RawOutputRef


class EvidenceOrigin(StrEnum):
    EXPLICIT_CONFIG = "EXPLICIT_CONFIG"
    OBSERVED_STATE = "OBSERVED_STATE"
    UNKNOWN = "UNKNOWN"


class EvidenceSpan(StrictModel):
    """引用一次观测中某个输出流的连续原文行。"""

    span_id: str = Field(pattern=r"^E[1-9][0-9]*$")
    observation_id: str = Field(pattern=r"^O[1-9][0-9]*$")
    stream: OutputStream
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)

    def overlaps(self, other: "EvidenceSpan") -> bool:
        """比较同一 Case 内两个闭区间是否重叠。"""
        return (
            self.observation_id == other.observation_id
            and self.stream == other.stream
            and self.start_line <= other.end_line
            and other.start_line <= self.end_line
        )

    @model_validator(mode="after")
    def check_span(self) -> Self:
        if self.end_line < self.start_line:
            raise ValueError("end_line must be >= start_line")
        return self


def register_span(
    tx, case_id: str, observation_id: str, raw: RawOutputRef, start: int, data: bytes,
    *, capture: bytes | None = None,
) -> EvidenceSpan:
    """Register a verified archive window under the writer transaction, never a receipt."""
    source = tx.observation(case_id, observation_id)
    if source is None or source.case_id != case_id or source.observation_id != observation_id:
        raise ContractViolation("EVIDENCE_SPAN_INVALID")
    if raw not in source.outputs or raw.stream != "stdout":
        raise ContractViolation("EVIDENCE_SPAN_INVALID")
    from anthill.host.policy import authorize_raw_stream

    case = tx.get(case_id)
    _, authorized = authorize_raw_stream(case, case, source, raw.stream)
    if authorized != raw:
        raise ContractViolation("EVIDENCE_SPAN_INVALID")
    # The caller must supply the capture it already obtained under authorization
    # and a scan budget. Registration itself must not perform another archive read.
    if capture is None:
        raise ContractViolation("EVIDENCE_CAPTURE_REQUIRED")
    if type(start) is not int or not isinstance(data, bytes):
        raise ContractViolation("EVIDENCE_ARCHIVE_INTEGRITY")
    end = start + len(data)
    if start < 0 or end > len(capture) or not data or capture[start:end] != data:
        raise ContractViolation("EVIDENCE_ARCHIVE_INTEGRITY")
    if (start and capture[start - 1:start] != b"\n") or (
        end < len(capture) and capture[end - 1:end] != b"\n"
    ):
        raise ContractViolation("EVIDENCE_LINE_BOUNDARY_INVALID")
    start_line = capture.count(b"\n", 0, start) + 1
    end_line = capture.count(b"\n", 0, end) + int(capture[end - 1:end] != b"\n")
    if line_bounds(raw, capture, start_line, end_line) != (start, end):
        raise ContractViolation("EVIDENCE_ARCHIVE_INTEGRITY")
    for span in tx.observation_spans(case_id, observation_id):
        if (span.stream, span.start_line, span.end_line) == (raw.stream, start_line, end_line):
            span_id = span.span_id
            break
    else:
        span_id = tx.next_span_id(case_id)
    candidate = EvidenceSpan(span_id=span_id, observation_id=observation_id,
                             stream=raw.stream, start_line=start_line, end_line=end_line)
    retained, _ = tx.retain_span(case_id, candidate)
    return retained
