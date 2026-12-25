"""Byte coverage of one capture, independent of its diagnostic interpretation."""

from __future__ import annotations

from enum import StrEnum

from pydantic import Field

from anthill.contracts.base import StrictModel

class CoverageCompleteness(StrEnum):
    COMPLETE = "COMPLETE"
    PARTIAL = "PARTIAL"
    UNKNOWN = "UNKNOWN"


class NegativeProofStatus(StrEnum):
    CLOSED_WORLD = "CLOSED_WORLD"
    OPEN_WORLD = "OPEN_WORLD"
    UNKNOWN = "UNKNOWN"


class Coverage(StrictModel):
    """Scope of the captured view. Byte completeness alone cannot prove absence."""

    domain: str = Field(min_length=1)
    completeness: CoverageCompleteness = CoverageCompleteness.UNKNOWN
    negative_proof: NegativeProofStatus = NegativeProofStatus.OPEN_WORLD


def range_gaps(
    bounds: tuple[int, int],
    spans: list[tuple[int, int, str]],
) -> list[tuple[int, int]]:
    cursor, end = bounds
    missing = []
    for left, right, _ in sorted(spans):
        if right <= cursor or left >= end:
            continue
        right = min(right, end)
        if left > cursor:
            missing.append((cursor, left))
        cursor = max(cursor, right)
    if cursor < end:
        missing.append((cursor, end))
    return missing
