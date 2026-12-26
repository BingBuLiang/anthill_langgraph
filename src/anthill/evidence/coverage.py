"""Byte coverage of one capture, independent of its diagnostic interpretation."""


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
