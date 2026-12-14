"""Evidence coverage and absence proof semantics (L2 Observation & Evidence).

This module implements coverage-based reasoning rules, determining whether an
observation's coverage is sufficient to prove negative claims (absence of entities).
"""

from collections.abc import Callable, Collection, Mapping

from anthill.evidence.capture import configuration_capture, configuration_capture_complete
from anthill.evidence.excerpts import EvidenceSpan
from anthill.evidence.observation_records import ObservationRecord
from anthill.evidence.status import EvidenceOrigin, ObservationStatus
from anthill.evidence.records import EvidenceRecord


def observed_absence_domain(record: EvidenceRecord) -> str | None:
    """Return the closed domain of an explicit negative field observation."""
    domain = record.coverage.domain
    if (record.origin is EvidenceOrigin.OBSERVED_STATE
            and record.fact.get("present") is False
            and record.coverage.can_prove_absence(domain)):
        return domain
    return None


def range_gaps(
    bounds: tuple[int, int], spans: list[tuple[int, int, str]],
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
        scope is None or scope[0] is not None
        or not config_epoch or source.payload.get("config_epoch") != config_epoch
        or source.raw_archive_status != "AVAILABLE"
        or source.status is not ObservationStatus.SUCCEEDED
        or source.truncated or source.error_code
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
        if span.observation_id == source.observation_id and span.stream == "stdout"
        and span.blob_digest == blob.digest and span.end_byte <= blob.captured_bytes
    ]
    return not range_gaps((0, blob.captured_bytes), intervals) and configuration_capture_complete(
        read_capture(blob.digest, blob.captured_bytes), scope[1],
    )


def unread_handoffs(
    locators: Mapping[tuple[str, int, int | None], str], *, coverage: Callable[..., dict | None],
) -> dict[tuple[str, int, int | None], str]:
    """Intersect each handoff with the authorized receiver's unconfirmed bytes.

    A proposed request or an outstanding transport reservation is not a receipt.
    Do not donate the sender's coverage, or expand a caller's exact byte range.
    """
    unread = {}
    checked = {}
    for locator, digest in locators.items():
        observation, start, end = locator
        key = observation, digest
        if key not in checked:
            checked[key] = coverage(observation, expected_digest=digest)
        if (source := checked[key]) is None:
            continue
        stop = source["captured_bytes"] if end is None else end
        if not 0 <= start < stop <= source["captured_bytes"]:
            continue
        for left, right in source["unread_ranges"]:
            lower, upper = max(left, start), min(right, stop)
            if lower < upper:
                gap = locator if (lower, upper) == (start, stop) else (observation, lower, upper)
                unread[gap] = digest
    return unread
