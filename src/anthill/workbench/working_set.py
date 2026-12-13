"""Project already authorized archive ranges. Host owns recovery and confirmation."""

from collections.abc import Callable, Iterable
from hashlib import sha256
from json import dumps

from anthill.evidence.coverage import range_gaps
from anthill.evidence.receipts import Receipt


def projection_basis(context: dict, *, explicit=(), confirmed_counter_reports=()) -> tuple[set[str], set[str]]:
    """Extract bounded signal from the existing, authorized knowledge projection.

    The visible graph is already version-checked. A graph edge alone never
    grants decision priority; only the Host-selected independent reports do.
    """
    decisions = {ref for ref in explicit if isinstance(ref, str)}
    graph = context.get("cognition_graph") or {}
    associated = {node["ref"] for node in graph.get("nodes", ())
                  if node.get("kind") == "evidence" and isinstance(node.get("ref"), str)}
    for report in confirmed_counter_reports:
        if (report.get("status", report.get("conclusion")) == "REFUTED"
                and report.get("coverage") == "FULL_MECHANISM"
                and report.get("execution_outcome") in {"COMPLETED", "PARTIAL"}):
            decisions.update(ref for ref in report.get("material_refs", ()) if isinstance(ref, str))
    return decisions, associated


def _working_piece(window: dict, start: int, end: int) -> dict | None:
    if (start, end) == (window["start_byte"], window["end_byte"]):
        return window
    if window.get("text_lossy"):
        return None
    offset = window["start_byte"]
    data = window["text"].encode()[start-offset:end-offset]
    try:
        text = data.decode()
    except UnicodeDecodeError:
        return None
    digest = sha256(data).hexdigest()
    identity = sha256(dumps([window["receipt_id"], start, end, digest]).encode()).hexdigest()
    piece = {**window, "start_byte": start, "end_byte": end, "text": text,
             "slice_digest": digest, "receipt_id": identity}
    piece.pop("evidence_ref", None)
    if isinstance(piece.get("start_line"), int):
        piece["start_line"] += window["text"].encode()[:start-offset].count(b"\n")
    if "next_byte" in piece and end < window["end_byte"]:
        piece["next_byte"] = end
    return piece


def select_working_set(
    windows: Iterable[tuple[Receipt, dict, int]], *,
    fits: Callable[[list[dict]], bool],
) -> list[dict]:
    """Keep the runtime restore projection's union, pressure order and UTF-8 boundaries."""
    candidates = list(windows)

    def rank(item):
        receipt, window, turn = item
        return (-turn, len(window["text"].encode()), receipt.observation_id, str(receipt.stream),
                receipt.start, receipt.end, receipt.blob_digest, receipt.slice_digest)

    def choose(pressure):
        selected = []
        coverage = {}
        source_order = {}
        for receipt, window, _ in sorted(candidates, key=rank) if pressure else candidates:
            ranges = coverage.setdefault(receipt.source, [])
            display = source_order.setdefault(receipt.source, len(source_order))
            for left, right in range_gaps((receipt.start, receipt.end), ranges):
                def trial(end):
                    piece = _working_piece(window, left, end)
                    if piece is None:
                        return None
                    piece = {**piece, "capture_ref": receipt.observation_id}
                    rows = sorted([*selected, (display, left, piece)], key=lambda row: row[:2])
                    return rows if not pressure or fits([row[2] for row in rows]) else None

                result = trial(right)
                if pressure and result is None:
                    # A prefix can be displayed but has no independent citation authority.
                    boundaries = [
                        left + n for n, byte in enumerate(
                            window["text"].encode()[left-receipt.start:right-receipt.start],
                        ) if n and byte & 0xC0 != 0x80
                    ]
                    lo, hi = 0, len(boundaries) - 1
                    while lo <= hi:
                        midpoint = (lo + hi) // 2
                        end = boundaries[midpoint]
                        if partial := trial(end):
                            right, result = end, partial
                            lo = midpoint + 1
                        else:
                            hi = midpoint - 1
                if result is not None:
                    selected = result
                    ranges.append((left, right, ""))
        return [row[2] for row in selected]

    complete = choose(False)
    return complete if fits(complete) else choose(True)
