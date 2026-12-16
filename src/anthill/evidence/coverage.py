"""Byte coverage of one capture, independent of its diagnostic interpretation."""

from __future__ import annotations

from collections.abc import Callable, Collection
from enum import StrEnum
from hashlib import sha256
from typing import TYPE_CHECKING

from pydantic import Field

from anthill.contracts.base import StrictModel
from anthill.evidence.capture import configuration_capture, configuration_capture_complete
from anthill.evidence.observations import ObservationRecord, ObservationStatus

if TYPE_CHECKING:
    from anthill.evidence.pool import EvidenceSpan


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


def complete_configuration_coverage(
    source: ObservationRecord,
    windows: Collection[EvidenceSpan],
    config_epoch: str | None,
    read_capture: Callable[[str, int], bytes],
) -> bool:
    """Check a single capture's complete range, not a proposition about its contents.

    The caller supplies already authenticated and confirmed windows for a single
    reader. Restricted views cannot prove a complete location scope from prose alone.
    """
    scope = configuration_capture(source)
    if (
        scope is None
        or scope[0] is not None
        or not config_epoch
        or source.payload.get("config_epoch") != config_epoch
        or source.raw_archive_status != "AVAILABLE"
        or source.status is not ObservationStatus.SUCCEEDED
        or source.truncated
        or source.payload.get("query_warning")
        or source.error_code
        or source.exit_code not in (None, 0)
        or source.payload.get("cli_status") in {"COMMAND_ERROR", "EMPTY_OUTPUT"}
    ):
        return False
    stdout = [ref for ref in source.raw_output_refs if ref.stream == "stdout"]
    if len(stdout) != 1:
        return False
    blob = stdout[0]
    if blob.capture_complete is not True or blob.truncated or blob.captured_bytes <= 0:
        return False
    intervals = [
        (span.start_byte, span.end_byte, span.slice_digest)
        for span in windows
        if span.observation_id == source.observation_id
        and span.version == source.version
        and span.device == source.device
        and span.captured_bytes == blob.captured_bytes
        and span.stream == "stdout"
        and span.blob_digest == blob.digest
        and span.end_byte <= blob.captured_bytes
    ]
    if range_gaps((0, blob.captured_bytes), intervals):
        return False
    data = read_capture(blob.digest, blob.captured_bytes)
    return (
        len(data) == blob.captured_bytes
        and sha256(data).hexdigest() == blob.digest
        and all(sha256(data[start:end]).hexdigest() == digest for start, end, digest in intervals)
        and configuration_capture_complete(data, scope[1])
    )
