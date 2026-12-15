"""Literal search over verified bytes. Keep overlapping matches at page boundaries."""

from dataclasses import dataclass

from anthill.evidence.anchors import RawOutputWindow


@dataclass(frozen=True, slots=True)
class RawSearchPage:
    scanned_until: int
    next_offset: int | None
    windows: tuple[tuple[int, RawOutputWindow], ...]
    match_lines: tuple[int, ...] = ()


def search_page(data: bytes, needle: bytes, start: int, end: int) -> RawSearchPage:
    size = len(data)
    if not needle or not 0 <= start <= end <= size:
        raise ValueError("invalid search bounds")
    limit = min(start + 65_536, end)
    overlap = min(end, limit + len(needle) - 1)
    windows = []
    match_lines = []
    cursor = start
    while len(windows) < 10:
        match = data.find(needle, cursor, overlap)
        if match < 0 or match >= limit:
            cursor = limit
            break
        left = data.rfind(b"\n", max(0, match - 64), match) + 1
        left = max(left, match - 64)
        right = match + len(needle)
        newline = data.find(b"\n", right, min(size, right + 64))
        right = newline + 1 if newline >= 0 else min(size, right + 64)
        windows.append((match, RawOutputWindow(left, data[left:right], size)))
        match_lines.append(data.count(b"\n", 0, match) + 1)
        cursor = match + 1
    scanned = min(overlap, cursor + len(needle) - 1)
    return RawSearchPage(
        scanned,
        cursor if cursor < end else None,
        tuple(windows),
        tuple(match_lines),
    )
