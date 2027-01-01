"""Pure demand and pre-capacity selection. No archive, clock or delivery writes."""

from dataclasses import dataclass

from anthill.context.material_ranges import Ranges, Span, segments
from anthill.context.working_set_facts import Access, Facts, Indeterminate, Scope

# V1 shares one interval for delivery/focus protection and background cleanup.
K = 3


@dataclass(frozen=True)
class Reason:
    kind: str
    identity: str
    start: int | None = None


@dataclass(frozen=True)
class Demand:
    keep: Ranges
    load: Ranges
    reasons: tuple[tuple[Span, frozenset[Reason]], ...]
    gaps: frozenset[str]


def demand(facts: Facts, k: int, recoverable: Ranges) -> Demand:
    if type(k) is not int or k < 1:
        raise ValueError("K must be a positive integer")
    tagged = []
    loads = []
    gaps = set()

    empty = Ranges()

    def add(kind, key, ranges, load=empty, start=None):
        reason = Reason(kind, key, start)
        tagged.extend((s, reason) for s in (ranges | load).spans)
        loads.extend(load.spans)

    for key, ranges in facts.pending:
        add("D", key, ranges, ranges)
    for start, ranges in facts.grace:
        if 0 <= facts.t - start < k:
            add("G", "delivery", ranges, start=start)
    for key, start, ranges in facts.focus:
        if 0 <= facts.t - start < k:
            add("F", key, ranges, start=start)
    for e in facts.events:
        if e.kind == "reuse":
            add("X", e.identity, e.ranges, e.ranges)
        elif e.kind in {"create", "revise"}:
            add("F", e.identity, e.ranges & facts.previous)
    for root in facts.active:
        if root.gap:
            gaps.add(root.identity)
        if root.kind == "assignment":
            add("F", root.identity, root.ranges)
            add("D", root.identity, root.load, root.load)
        kind = {"activity": "F", "conflict": "X", "integrity": "P"}.get(root.kind)
        if kind:
            add(kind, root.identity, root.ranges, root.load)
    add("P", "unrecoverable", facts.previous - recoverable)
    return Demand(Ranges(s for s, _ in tagged), Ranges(loads), tuple(segments(tagged)),
                  frozenset(gaps))


@dataclass(frozen=True)
class Selection:
    scope: Scope
    selected_ranges: Ranges
    protection_reasons: tuple[tuple[Span, frozenset[Reason]], ...]
    pending_delivery: Ranges
    keep: Ranges
    protected_before: Ranges
    gaps: frozenset[str]


def select(facts: Facts, k: int, access: Access) -> Selection:
    """Freeze one authorized upper bound, before any SCP candidate is built."""
    if access.scope != facts.scope:
        raise Indeterminate("Access belongs to another instance or case")
    authorized, recoverable = access.authorized, access.recoverable
    needs = demand(facts, k, recoverable)
    reuse = Ranges(span for span, reasons in needs.reasons
                   if any(r.kind == "X" and r.identity.startswith("feedback:") for r in reasons))
    if not authorized.covers(reuse):
        raise Indeterminate("Reuse range no longer authorized")
    resident = facts.previous & authorized
    load = needs.load & authorized
    keep = needs.keep & authorized
    protected = resident & (keep | load)

    cleanup = Ranges()
    for e in facts.events:
        if e.kind in {"read", "evidence", "create", "revise"}:
            cleanup |= e.ranges
            if e.kind == "revise":
                cleanup |= e.old
        elif e.kind in {"delegate", "resolved", "investigation_ended"}:
            sources = {s.source for s in e.ranges.spans}
            cleanup |= Ranges(s for s in resident.spans if s.source in sources)
        elif e.kind in {"phase_change", "stall"}:
            cleanup = resident
            break
    if facts.t > 1 and (facts.t - 1) % k == 0:
        cleanup |= facts.previous - facts.protected - facts.unknown
    remove = (resident & cleanup & recoverable) - protected
    selected = load | (resident - remove)
    gaps = needs.gaps
    if needs.load - authorized:
        gaps |= {"unauthorized"}
    reasons = tuple((piece, labels) for span, labels in needs.reasons
                    for piece in (Ranges([span]) & authorized).spans)
    return Selection(facts.scope, selected, reasons, load, keep, protected, gaps)


def capacity_ranges(choice, access):
    """Return disjoint SCP step 5/6 ranges. Hard requirements win every overlap."""
    if choice.scope != access.scope or not access.authorized.covers(choice.selected_ranges):
        raise Indeterminate("Working set access changed")
    mandatory = choice.pending_delivery | Ranges(
        span for span, reasons in choice.protection_reasons
        if any(r.kind in {"D", "X", "P"} for r in reasons)
    )
    eligible = (choice.selected_ranges & access.recoverable) - mandatory
    return eligible - choice.keep, eligible & choice.keep
