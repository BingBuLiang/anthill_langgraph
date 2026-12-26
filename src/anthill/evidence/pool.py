"""Immutable, case-local anchors stored in the existing SQLite transaction."""

from typing import Self

from pydantic import Field, model_validator

from anthill.contracts.base import StrictModel
from anthill.evidence.observations import OutputStream


class EvidenceSpan(StrictModel):
    """引用一次观测中某个输出流的连续原文行。"""

    span_id: str = Field(pattern=r"^E[1-9][0-9]*$")
    observation_id: str = Field(pattern=r"^O[1-9][0-9]*$")
    stream: OutputStream
    start_line: int = Field(ge=1, strict=True)
    end_line: int = Field(ge=1, strict=True)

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


def register_span(tx, case_id, observation_id, stream, first, last):
    """The SQLite writer serializes allocation and returns the exact existing range."""
    return tx.retain_span(case_id, EvidenceSpan(
        span_id=tx.next_span_id(case_id), observation_id=observation_id,
        stream=stream, start_line=first, end_line=last,
    ))
