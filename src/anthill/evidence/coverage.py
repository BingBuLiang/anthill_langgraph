"""Evidence coverage and absence proof semantics (L2 Observation & Evidence).

This module implements coverage-based reasoning rules, determining whether an
observation's coverage is sufficient to prove negative claims (absence of entities).
"""

from collections.abc import Callable, Mapping

from anthill.evidence.status import EvidenceOrigin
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
