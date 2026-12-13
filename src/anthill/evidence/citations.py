"""Authenticate cited intervals without filling gaps or changing archive identities."""

import re
from collections import defaultdict
from collections.abc import Collection, Iterator

from anthill.evidence.observation_records import ObservationRecord, RawOutputRef

type Window = tuple[ObservationRecord, RawOutputRef, int, int, bytes]


def citation_segments(windows: Collection[Window]) -> Iterator[Window]:
    """Merge only contiguous/overlapping bytes of one cited archive identity."""
    grouped = defaultdict(list)
    for window in windows:
        grouped[(window[0].observation_id, window[1].digest)].append(window)
    for pieces in grouped.values():
        prior = None
        for row, raw, start, end, data in sorted(pieces, key=lambda item: item[2:4]):
            if prior is None or start > prior[3]:
                if prior is not None:
                    yield prior
                prior = (row, raw, start, end, data)
            elif end > prior[3]:
                prior = (row, raw, prior[2], end, prior[4] + data[prior[3] - start:])
        if prior is not None:
            yield prior


def source_lines(window: Window) -> list[str]:
    row, raw, start, end, data = window
    lines = data.splitlines(keepends=True)
    if start and lines:
        lines = lines[1:]  # cannot prove the boundary before this window
    if lines and (end != raw.captured_bytes or not raw.capture_complete or row.truncated) and not (
        lines[-1].endswith(b"\n")
    ):
        lines.pop()
    out = (line.decode("utf-8", errors="replace").strip() for line in lines if line.strip())
    return [line for line in out if not re.search(
        r"(?i)^(?:[<\[]|error\b|failed\b|unrecognized\b|invalid\b)|"
        r"\b(?:does not exist|not found|no such)\b", line,
    )]


def covered_sources(
    windows: dict[str, tuple[Window, ...]], obs: str, digest: str, lo: int, hi: int,
) -> set[str]:
    cursor, refs = lo, set()
    for start, end, ref in sorted(
        (start, end, ref) for ref, rows in windows.items() for row, raw, start, end, _ in rows
        if row.observation_id == obs and raw.digest == digest and start < hi and lo < end
    ):
        if start <= cursor < end:
            cursor = end
            refs.add(ref)
            if cursor >= hi:
                return refs
    return set()


def merge_ranges(ranges: Collection[tuple[int, int]]) -> list[list[int]]:
    merged: list[list[int]] = []
    for start, end in sorted(ranges):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(end, merged[-1][1])
        else:
            merged.append([start, end])
    return merged
