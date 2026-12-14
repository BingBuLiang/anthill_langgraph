"""Observation projection only. Inputs are authorized against one immutable request baseline.

No history mutation or delivery acknowledgement occurs here. History supplies windows in
persisted event order and prior range facts from confirmed, Agent-local opportunities.
"""

from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from hashlib import sha256
from json import dumps
from typing import Literal, NamedTuple

from anthill.evidence.coverage import range_gaps
from anthill.evidence.receipts import Receipt

type Span = tuple[int, int]  # absolute archive coordinates, half-open
type Spans = tuple[Span, ...]
type Scope = tuple[str, str, str | None]  # Case, Agent, Assignment
type Access = Literal["CURRENT", "HISTORICAL"]


@dataclass(frozen=True, slots=True)
class Window:
    scope: Scope
    receipt: Receipt
    text: str | None
    incoming: Literal["NEW", "RESTORED"] | None = None
    required: Spans = ()  # counterevidence, conflict or necessary scope proof
    anchors: Spans = ()  # optional, independently deliverable slices
    covered: Spans = ()  # confirmed exact structural association, not mere mention
    direct: Spans = ()  # explicit current references
    segment_ends: tuple[int, ...] = ()  # legal archive boundaries, never guessed here


@dataclass(frozen=True, slots=True)
class Delivery:
    """One coordinate of the previous confirmed view, not an accumulated event log."""

    scope: Scope
    source: tuple  # Receipt.source, including version, epochs and digest
    span: Span
    first: int
    last_use: int | None = None
    resident: bool = True


class Usage(NamedTuple):
    tokens: int
    bytes: int


class Budget(NamedTuple):
    tokens: int | None = None
    bytes: int | None = None


def input_budget(*, window=None, reserve=0, margin=0, provider=None, host=None, max_bytes=None):
    """For a shared input/output context only; other providers pass their input limits."""
    if any(type(v) is not int or v < 0 for v in
           (window, reserve, margin, provider, host, max_bytes) if v is not None):
        raise ValueError("Invalid capacity constraint")
    limits = [v for v in (provider, host) if v is not None]
    if window is not None:
        limits.append(window - reserve - margin)
    return Budget(min(limits, default=None), max_bytes)


class ContextCapacityExceeded(Exception):
    def __init__(self, usage, budget, changes, units):
        self.usage, self.budget, self.changes = usage, budget, tuple(changes)
        self.over = tuple(key for key in ("tokens", "bytes")
                          if getattr(budget, key) is not None
                          and getattr(usage, key) > getattr(budget, key))
        self.protected = tuple((u.owner, u.span, u.tier) for u in units if u.tier < 2)
        super().__init__(f"No safe reduction of the mandatory request: {usage} exceeds {budget}")


class Projection(NamedTuple):
    request: bytes
    usage: Usage
    rows: tuple[dict, ...]
    audit: tuple[dict, ...]
    changes: tuple[dict, ...]


@dataclass(frozen=True, slots=True)
class _Unit:
    owner: int  # first eligible history slot
    order: int  # incoming event order can differ from canonical display order
    span: Span
    tier: int
    first: int | None
    last_use: int | None
    stable_id: tuple
    required: bool
    slices: Spans
    segment_ends: tuple[int, ...]


def _union(spans: Iterable[Span]) -> Spans:
    result: list[Span] = []
    for a, b in sorted(spans):
        if result and a <= result[-1][1]:
            result[-1] = result[-1][0], max(result[-1][1], b)
        else:
            result.append((a, b))
    return tuple(result)


def _validated(window, access):
    r = window.receipt
    ref = r.raw_ref
    if not (ref.stream == r.stream and ref.digest == r.blob_digest
            and 0 <= r.start < r.end <= ref.captured_bytes):
        raise ValueError("Inconsistent observation coordinates")
    if window.incoming not in (None, "NEW", "RESTORED"):
        raise ValueError("Unknown delivery origin")
    if access == "HISTORICAL" and window.incoming != "RESTORED":
        return None
    if window.text is None:
        return None
    body = window.text.encode()
    if len(body) != r.end - r.start or sha256(body).hexdigest() != r.slice_digest:
        raise ValueError("Observation window does not match its receipt")
    if r.start == 0 and r.end == ref.captured_bytes and r.slice_digest != r.blob_digest:
        raise ValueError("Conflicting full observation digest")
    return body


def _units(windows, previous, scope, authorize, opportunity, grace):
    groups = defaultdict(list)
    prior = defaultdict(list)
    for fact in previous:
        if fact.scope == scope:
            if not (0 < fact.first < opportunity and fact.span[0] < fact.span[1]
                    and (fact.last_use is None or fact.first <= fact.last_use <= opportunity)):
                raise ValueError("Invalid Agent-local delivery metadata")
            prior[fact.source].append(fact)
    data, access = {}, {}
    for index, window in enumerate(windows):
        r = window.receipt
        if window.scope != scope or r.case_id != scope[0]:
            continue
        mode = authorize(window)
        if mode not in ("CURRENT", "HISTORICAL"):
            continue
        if mode == "CURRENT" and r.epoch_match not in ("CURRENT", "MATCH"):
            continue
        data[index] = _validated(window, mode)
        access[index] = mode
        groups[r.source, mode].append(index)

    units = []
    for (source, mode), indices in groups.items():
        if len({windows[i].receipt.raw_ref.captured_bytes for i in indices}) != 1:
            raise ValueError("Conflicting archive sizes")
        facts = prior[source]
        identity = dumps((scope, source, mode), sort_keys=True)
        cuts = {point for fact in facts for point in fact.span}
        required, covered, direct, anchors, ends = [], [], [], [], []
        for i in indices:
            w = windows[i]
            r = w.receipt
            cuts.update((r.start, r.end))
            raw = data[i]
            if raw is None:
                if w.required and mode == "CURRENT":
                    raise ValueError("Cannot establish mandatory proof boundaries")
                continue

            def boundary(p, r=r, raw=raw):
                return r.start <= p <= r.end and (p == r.end or raw[p-r.start] & 0xC0 != 0x80)

            for spans, target in ((w.required, required), (w.covered, covered),
                                  (w.direct, direct), (w.anchors, anchors)):
                for a, b in spans:
                    if a < b and boundary(a) and boundary(b):
                        target.append((a, b))
                    elif target is required:
                        # Unsafe proof boundaries cannot justify discarding any of this window.
                        required.append((r.start, r.end))
            if w.incoming:
                ends.extend(p for p in w.segment_ends if boundary(p))
        for span in required + direct + covered:
            cuts.update(span)
        points = sorted(cuts)
        for a, b in zip(points, points[1:], strict=False):
            events = [i for i in indices
                      if windows[i].receipt.start <= a and b <= windows[i].receipt.end]
            if not events:
                continue
            old = [f for f in facts if f.span[0] <= a and b <= f.span[1]]
            if len({f.resident for f in old}) > 1:
                raise ValueError("Conflicting prior residency for one range")
            first = min((f.first for f in old), default=None)
            used = max((f.last_use for f in old if f.last_use is not None), default=None)
            incoming = [i for i in events if windows[i].incoming and (
                mode == "CURRENT" or windows[i].incoming == "RESTORED"
            )]
            protected = any(x <= a and b <= y for x, y in required)
            if not incoming and (mode != "CURRENT" or not any(f.resident for f in old)):
                if protected:
                    raise ValueError("Required range needs explicit, authorized delivery")
                continue
            owners = [i for i in events if data[i] is not None]
            if not owners or any(data[i] is None for i in incoming):
                raise ValueError("Missing resident or requested observation body")
            chunks = {data[i][a-windows[i].receipt.start:b-windows[i].receipt.start]
                      for i in owners}
            if len(chunks) != 1:
                raise ValueError("Conflicting bytes for the same immutable range")
            next(iter(chunks)).decode()  # never cut inside a UTF-8 code point
            if incoming:
                tier = 0
            elif protected:
                tier = 1
            elif (first is not None and opportunity - first <= grace
                  and not any(x <= a and b <= y for x, y in covered)):
                tier = 2
            elif any(x <= a and b <= y for x, y in direct):
                tier = 3
            else:
                tier = 4
            slices = _union((max(a, x), min(b, y)) for x, y in anchors if x < b and y > a)
            legal = tuple(sorted({p for p in ends if a < p < b}, reverse=True))
            units.append(_Unit(
                owners[0], incoming[0] if incoming else owners[0], (a, b), tier, first, used,
                (identity, a, b), protected, slices, legal,
            ))
    return units, data, access


def _render(windows, units, retained, data, access):
    displayed = defaultdict(list)
    visible = defaultdict(list)
    for unit, kept in zip(units, retained, strict=True):
        displayed[unit.owner].extend(kept)
        visible[unit.stable_id[0]].extend(kept)
    rows = []
    for i, window in enumerate(windows):
        if i not in access:
            rows.append({"status": "EXCLUDED"})
            continue
        r = window.receipt
        identity = dumps((window.scope, r.source, access[i]), sort_keys=True)
        body = _union(displayed[i])
        missing = range_gaps((r.start, r.end), [(a, b, "") for a, b in visible[identity]])
        row = {
            "observation": r.observation_id, "stream": r.stream, "version": r.blob_digest,
            "epochs": r.epochs, "task_revision": r.task_revision, "applicability": access[i],
            "archive": (0, r.raw_ref.captured_bytes), "range": (r.start, r.end),
            "capture_complete": r.raw_ref.capture_complete, "truncated": r.raw_ref.truncated,
            "granularity": "FULL" if body == ((r.start, r.end),)
                           else "SLICES" if body else "REFERENCE",
        }
        if body:
            row["parts"] = [
                {"byte_range": (a, b), "text": data[i][a-r.start:b-r.start].decode()}
                for a, b in body
            ]
        if missing:
            row.update(partial=True, omitted=missing)
            if r.stream == "stdout" and access[i] == "CURRENT":
                row["restore"] = "read_observation"
            else:
                row["recovery"] = "Requires authorized archive access"
        rows.append(row)
    return tuple(rows)


def fit_capacity(
    windows: Iterable[Window], *, scope: Scope, opportunity: int, previous: Iterable[Delivery],
    authorize: Callable[[Window], Access | None], assemble: Callable[[tuple[dict, ...]], bytes],
    measure: Callable[[bytes], int], budget: Budget, grace: int = 3,
) -> Projection:
    """Assemble all SDK bytes, then choose only strictly beneficial raw reductions.

    assemble replaces the indexed payload slots in a fresh copy of the complete request;
    measure counts or conservatively estimates input tokens for exactly those bytes.
    opportunity is the next local inference, not an attempt count. The caller alone
    records actual delivery, first use and residency after confirmation.
    """
    if type(opportunity) is not int or type(grace) is not int or opportunity < 1 or grace < 0:
        raise ValueError("Invalid opportunity or grace")
    windows = tuple(windows)
    units, data, access = _units(windows, previous, scope, authorize, opportunity, grace)
    retained: list[Spans] = [(u.span,) for u in units]
    changes = []

    def evaluate(selection):
        rows = _render(windows, units, selection, data, access)
        request = assemble(rows)
        if not isinstance(request, bytes):
            raise ValueError("Expected serialized SDK request bytes")
        tokens = measure(request)
        if type(tokens) is not int or tokens < 0:
            raise ValueError("Expected a nonnegative token count")
        return request, Usage(tokens, len(request)), rows

    request, usage, rows = evaluate(retained)
    while True:
        token_pressure = budget.tokens is not None and usage.tokens > budget.tokens
        byte_pressure = budget.bytes is not None and usage.bytes > budget.bytes
        if not token_pressure and not byte_pressure:
            audit = tuple({
                "slot": u.owner, "range": u.span, "tier": u.tier,
                "first": u.first, "last_use": u.last_use, "projected": kept,
            } for u, kept in zip(units, retained, strict=True))
            return Projection(request, usage, rows, audit, tuple(changes))

        def trial(i, kept, current=usage, tok=token_pressure, size=byte_pressure):
            candidate = evaluate([*retained[:i], kept, *retained[i+1:]])
            after = candidate[1]
            dt, db = current.tokens - after.tokens, current.bytes - after.bytes
            if min(dt, db) < 0 or not (tok and dt or size and db):
                return None
            return ((-dt, -db) if tok else (-db, -dt)), candidate

        best = None
        for i, u in enumerate(units):
            if u.tier < 2 or not retained[i]:
                continue
            rank = (-u.tier, u.last_use if u.last_use is not None else u.first)
            if best and rank > best[0][:2]:
                continue
            choices = [u.slices, ()] if u.slices and retained[i] != u.slices else [()]
            for kept in choices:
                if kept == retained[i] or not (candidate := trial(i, kept)):
                    continue
                key = (*rank, *candidate[0], u.stable_id)
                if not best or key < best[0]:
                    best = key, i, kept, candidate[1]
                break
        if best is None:
            # Preserve earlier results first. Only try legal, non-empty prefixes.
            for i in sorted(range(len(units)), key=lambda j: (units[j].order, units[j].span),
                            reverse=True):
                u = units[i]
                if u.tier != 0 or u.required:
                    continue
                for end in u.segment_ends:
                    if end >= retained[i][0][1]:
                        continue
                    kept = ((u.span[0], end),)
                    if candidate := trial(i, kept):
                        best = (), i, kept, candidate[1]
                        break
                if best:
                    break
        if best is None:
            raise ContextCapacityExceeded(usage, budget, changes, units)
        _, index, kept, (request, after, rows) = best
        unit = units[index]
        changes.append({
            "slot": unit.owner, "range": unit.span, "tier": unit.tier, "retained": kept,
            "last_use": unit.last_use, "first": unit.first,
            "before": usage, "after": after,
            "reason": "PARTIAL" if unit.tier == 0 else "CAPACITY",
        })
        retained[index] = kept
        usage = after
