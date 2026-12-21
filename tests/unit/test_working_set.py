from dataclasses import FrozenInstanceError, replace

import pytest

from anthill.context.material_ranges import Ranges, Source, Span
from anthill.context.working_set import Access, demand, select
from anthill.context.working_set_facts import (
    Attempt,
    Event,
    Indeterminate,
    conflicts,
    new_delegation,
    read_event,
    reconstruct,
)
from anthill.host.dispatch import REPEATED_READ
from anthill.reasoning.records import BoundRef, Producer, Relation, RelationKind

S = ("case", "actor")
A = Source("case", "O1", "v1", "stdout")
B = replace(A, observation_id="O2")


def part(a, b, source=A):
    return Ranges([Span(source, a, b)])


def kinds(d):
    return {(s.start, s.end): {r.kind for r in reasons} for s, reasons in d.reasons}


def test_round_snapshot_and_late_arrival():
    e = Event(S, "late", "create", part(0, 1))
    history = [Attempt(S, str(i), Ranges(), True) for i in range(3)]
    history.append(Attempt(S, "retry", part(0, 1), False))
    for _ in range(3):
        facts = reconstruct(S, history, [e])
        assert facts.t == 4 and facts.events == (e,) and not facts.previous
    history.append(Attempt(S, "retry", part(0, 1), True))
    assert reconstruct(S, history * 2, [e]).t == 5
    assert reconstruct(S, history, [e]).events == (e,)
    history.append(Attempt(S, "next", part(0, 1), True, frozenset({"late"})))
    assert not reconstruct(S, history, [e]).events


def test_partial_read_and_grace():
    left, middle, right = part(400, 436), part(436, 470), part(470, 501)
    all_bytes = left | middle | right
    action = dict(actor="actor", name="read_observation", turn="t", ordinal=0, outcome="EXECUTED",
                  result={"status": "ALREADY_VISIBLE"})
    e = read_event("case", action, left, requested=all_bytes, meaningful=True)
    assert e is not None
    for change in (dict(outcome="REJECTED"), dict(outcome="FAILED"),
                   dict(reason_code=REPEATED_READ), dict(result={"status": "FAILED"})):
        assert read_event("case", action | change, left, requested=left, meaningful=True) is None
    assert read_event("case", action, left, requested=left, meaningful=False) is None
    assert read_event("case", action, left, meaningful=True) is None
    hist = [Attempt(S, "t", left, True)]
    d = demand(reconstruct(S, hist, [e]), 3, all_bytes)
    assert d.load == middle | right
    assert kinds(d) == {(400, 436): {"G", "F"}, (436, 501): {"D"}}
    hist.append(Attempt(S, "u", left | middle, True, frozenset({e.identity})))
    facts = reconstruct(S, hist, [e])
    assert facts.grace == ((1, left), (2, middle))
    assert demand(facts, 3, all_bytes).load == right
    hist.append(Attempt(S, "v", all_bytes, True))
    facts = reconstruct(S, hist, [e])
    assert facts.grace[-1] == (3, right)
    assert not demand(facts, 3, all_bytes).load
    assert kinds(demand(facts, 3, all_bytes))[(400, 436)] == {"F"}


def test_search_only_attached_ranges():
    action: dict = dict(actor="actor", name="search_observations", turn="t", ordinal=0,
                        outcome="EXECUTED", result={"match_locations": [{}]})
    assert read_event("case", action, Ranges(), requested=part(0, 99), meaningful=True) is None
    action["result"]["_search_windows"] = [dict(observation_id="O1", stream="stdout",
        _archive_digest="v1", start_byte=1, end_byte=3, text="ok")]
    event = read_event("case", action, Ranges(), meaningful=True)
    assert event is not None and event.load == part(1, 3)


def test_registration_and_activity_are_not_blanket_delivery():
    e37, e38 = part(0, 4), part(10, 20)
    events = [Event(S, "H1", "create", e37 | e38), Event(S, "FW_02:HRP", "investigating")]
    d = demand(reconstruct(S, [], events), 3, e37 | e38)
    assert not d.load and not d.keep
    events.append(Event(S, "inspect", "read", e37, e37))
    assert demand(reconstruct(S, [], events), 3, e37 | e38).load == e37
    roots = [Event(S, "check", "activity", e37), Event(S, "proof", "integrity", e38, e38)]
    d = demand(reconstruct(S, [], active=roots), 3, e37 | e38)
    assert d.keep == e37 | e38 and d.load == e38


def test_reasons_are_independent():
    old, x, focus = part(100, 200), part(150, 250), part(180, 220)
    root = Event(S, "report", "conflict", x, x)
    facts = reconstruct(S, [Attempt(S, "t", old, True)], [Event(S, "see", "read", focus)], [root])
    assert kinds(demand(facts, 2, old | x)) == {
        (100, 150): {"G"}, (150, 180): {"G", "X"}, (180, 200): {"G", "X", "F"},
        (200, 220): {"X", "F"}, (220, 250): {"X"},
    }
    later = replace(facts, t=3)
    d = demand(later, 2, old | x)
    assert d.keep == d.load == x
    d = demand(replace(later, active=()), 2, old | x)
    assert d.keep == focus and not d.load


def edge(src, dst, kind: RelationKind = "GROUNDS"):
    def bound(pin):
        ref, _, version = pin.partition("@")
        return BoundRef(ref=ref, version=int(version) if version else ref)
    return Relation(source=bound(src), target=bound(dst), relation=kind, reason="basis",
                    producer=Producer(role="test", instance_handle="actor"))


@pytest.mark.parametrize("verdict", ["REFUTED", "SUPPORTED", "UNDETERMINED", "PROVISIONAL"])
def test_report_exact_versions_and_independent_resolution(verdict):
    target, counter = "hyp:1@1", "claim:2@1"
    report = dict(receiver="actor", message_id="m", hypothesis=target, coverage="PARTIAL",
                  verdict=verdict,
                  references=[counter], claim_basis={counter: {"evidence": ["E2", "E3"]}})
    graph = [
        edge("E1", "claim:1@1"), edge("claim:1@1", target, "SUPPORTS"),
        edge("E2", counter), edge("claim:3@1", counter), edge("E3", "claim:3@1"),
        edge("E1", "hyp:2@1"), edge("E3", "hyp:2@1"), edge("E3", "hyp:1@3"),
    ]
    spans = {f"E{i}": Span(A, i, i + 1) for i in range(1, 4)}
    initial = list(conflicts("case", report, graph, spans.get, set()))
    assert len(initial) == int(verdict == "REFUTED")
    graph.append(edge(counter, target, "REFUTES"))
    roots = list(conflicts("case", report, graph, spans.get, {"ACKNOWLEDGED", "hyp:1@3"}))
    assert len(roots) == len(initial) + 1
    assert all(r.ranges == r.load == part(1, 3) and "PARTIAL" in r.identity for r in roots)
    assert list(conflicts("case", report, graph, spans.get, {roots[-1].identity})) == initial
    del spans["E1"]
    active = conflicts("case", report, graph, spans.get, set())
    d = demand(reconstruct(S, [], active=active), 1, part(1, 4))
    assert d.gaps and d.load == part(2, 3)


def test_authority_precedes_recovery_and_choice_is_immutable():
    old, new = part(0, 10), part(10, 20)
    facts = reconstruct(S, [Attempt(S, "t", old, True)], [Event(S, "next", "read", new, new)])
    choice = select(facts, 3, Access(S, part(5, 15), Ranges()))
    assert choice.selected_ranges == part(5, 15)
    assert choice.pending_delivery == part(10, 15)
    assert choice.protected_before == part(5, 10)
    assert choice.gaps == {"unauthorized"}
    assert all(5 <= s.start < s.end <= 15 for s, _ in choice.protection_reasons)
    with pytest.raises(FrozenInstanceError):
        choice.__setattr__("keep", Ranges())


def test_scopes_and_unknown_protection():
    a, b, old = part(0, 10), part(0, 10, B), part(0, 10, replace(A, stream="stderr"))
    all_bytes = a | b | old
    facts = reconstruct(S, [Attempt(S, str(i), all_bytes, True) for i in range(3)])
    assert facts.unknown == all_bytes
    assert select(facts, 3, Access(S, all_bytes, all_bytes)).selected_ranges == all_bytes
    facts = replace(facts, t=5)
    request = dict(name="request", outcome="ACCEPTED", request_id="m", reused=False,
                   turn="t", ordinal=0)
    for change in (dict(reused=True), dict(outcome="REJECTED"), dict(outcome="FAILED")):
        assert not new_delegation(request | change)

    def selected(*events, recoverable=all_bytes):
        access = Access(S, all_bytes, recoverable)
        return select(replace(facts, events=events), 3, access).selected_ranges

    for kind in ("report", "ledger_note", "acknowledged", "capacity", "create"):
        assert selected(Event(S, "e", kind, part(2, 4))) == all_bytes
    assert selected(Event(S, "e", "evidence", part(2, 4))) == all_bytes - part(2, 4)
    assert selected(Event(S, "e", "revise", b, old=part(2, 4))) == all_bytes - part(2, 4)
    assert new_delegation(request)
    assert selected(Event(S, "e", "delegate", part(2, 4))) == b | old
    for kind in ("resolved", "investigation_ended"):
        assert selected(Event(S, "e", kind, part(2, 4))) == b | old
        assert selected(Event(S, "e", kind)) == all_bytes
    for kind in ("stall", "phase_change"):
        assert selected(Event(S, "e", kind), recoverable=a) == b | old
        assert not selected(Event(S, "e", kind))


def simulate(history, events, active, k, allowed):
    facts = reconstruct(S, history, events, active)
    choice = select(facts, k, Access(S, allowed, allowed))
    assert select(facts, k, Access(S, allowed, allowed)) == choice
    actual = choice.selected_ranges  # ideal capacity, simulated delivery only
    assert actual - facts.previous == choice.pending_delivery - facts.previous
    assert allowed.covers(actual) and actual.covers(choice.protected_before)
    history.append(Attempt(S, str(facts.t), actual, True,
                           frozenset(e.identity for e in facts.events),
                           choice.keep | choice.pending_delivery))
    return choice


@pytest.mark.parametrize("k", [1, 2, 3, 5])
def test_pure_background_exit_bounds(k):
    history, events, exits = [], [], {}
    previous = Ranges()
    for t in range(1, 24):
        new = part(t * 2, t * 2 + 1)
        events.append(Event(S, str(t), "read", new, new))
        choice = simulate(history, events, (), k, part(0, 50))
        current = choice.selected_ranges
        for s in (previous - current).spans:
            exits[s.start // 2] = t
        if k == 3 and t in {7, 10}:
            assert [s.start // 2 for s in current.spans] == list(range(t - 3, t + 1))
        previous = current
    for start in range(1, 24 - 2 * k):
        assert k + 1 <= exits[start] - start <= 2 * k


def capture(oid, n):
    lines = [f"{oid} 第{i}行\r\n".encode() for i in range(1, n + 1)]
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line))
    source = replace(A, observation_id=oid)

    def window(first=1, last=n):
        return part(offsets[first - 1], offsets[last], source)

    return window, b"".join(lines)


def test_ten_round_selection():
    a, raw_a = capture("OA", 1000)
    b, raw_b = capture("OB", 1600)
    c, raw_c = capture("OC", 1200)
    raw = {"OA": raw_a, "OB": raw_b, "OC": raw_c}
    av, bz, bx, bp, cn = a(120, 160), b(415, 435), b(820, 845), b(900, 960), c(700, 760)
    h = av | bz | bp
    all_bytes = a() | b() | c()
    history, events = [], []
    expected = [a(), a() | b(), all_bytes, all_bytes, all_bytes, all_bytes,
                h, bz, bz | cn, h | bx | cn]
    totals = [1000, 2600, 3800, 3800, 3800, 3800, 123, 21, 82, 210]
    for t, event in enumerate([
        Event(S, "share", "handoff", a(), a()), Event(S, "B", "read", b(), b()),
        Event(S, "C", "read", c(), c()), Event(S, "BP", "read", bp), Event(S, "AV", "read", av),
        Event(S, "BZ", "read", bz), Event(S, "H1", "create", h), Event(S, "request", "delegate", h),
        Event(S, "CN", "read", cn, cn), Event(S, "report", "report"),
    ], 1):
        events.append(event)
        roots = [Event(S, "H1@1", "conflict", h | bx, h | bx)] if t == 10 else []
        if t == 9:
            branch = simulate(history.copy(), events + [Event(S, "phase", "phase_change")],
                              roots, 3, all_bytes)
            assert branch.selected_ranges == cn
        choice = simulate(history, events, roots, 3, all_bytes)
        assert choice.selected_ranges == expected[t - 1]
        assert sum(raw[s.source.observation_id][s.start:s.end].count(b"\n")
                   for s in choice.selected_ranges.spans) == totals[t - 1]
        assert not choice.gaps
        if t == 1:
            assert not choice.protected_before and reconstruct(S, history).protected == a()
        if t == 4:
            assert not (choice.keep & a())
        if t == 9:
            assert not (choice.keep & bz)
        if t == 10:
            assert choice.protected_before == bz | cn
            assert reconstruct(S, history).grace[-1] == (10, av | bp | bx)


@pytest.mark.parametrize("invalid", [0, -1, True, 1.5])
def test_invalid_strategy(invalid):
    with pytest.raises(ValueError, match="positive integer"):
        select(reconstruct(S, []), invalid, Access(S, Ranges(), Ranges()))


def test_one_shot_and_persistent_reasons_at_a_retry_boundary():
    material = part(0, 4)
    issued = Event(S, "request", "delegate", material)
    active = Event(S, "verify", "assignment", material, material)
    history = [Attempt(S, "failed", part(0, 2), False, frozenset({"request"}))]
    facts = reconstruct(S, history, [issued, issued], [active])
    assert facts.events == (issued,) and facts.t == 1
    assert not facts.grace and not facts.previous
    assert demand(facts, 1, material).load == material
    history.append(Attempt(S, "ok", material, True, frozenset({"request"})))
    facts = reconstruct(S, history, [issued], [replace(active, load=Ranges())])
    assert not facts.events and not facts.pending
    d = demand(facts, 1, material)
    assert d.keep == material and not d.load
    assert not demand(reconstruct(S, history, [issued]), 1, material).keep


@pytest.mark.parametrize("other", [("case", "peer"), ("other", "actor")])
def test_scope_mismatch_blocks_receipts_events_and_access(other):
    a = part(0, 10)
    history = [Attempt(S, "t", a, True)]
    event = Event(S, "read", "read", a, a)
    with pytest.raises(Indeterminate):
        reconstruct(other, history)
    with pytest.raises(Indeterminate):
        reconstruct(other, [], [event])
    with pytest.raises(Indeterminate):
        reconstruct(other, [], active=[Event(S, "work", "activity", a)])
    with pytest.raises(Indeterminate):
        select(reconstruct(S, history), 3, Access(other, a, a))


def test_same_instance_new_assignment_reassesses_roots_without_reset():
    old, shared, new = part(0, 8), part(2, 5), part(10, 20, B)
    history = [Attempt(S, str(t), old, True, protection=old) for t in range(1, 5)]
    access = Access(S, old | new, old | new)
    first = Event(S, "Q1", "assignment", old)
    assert select(reconstruct(S, history, active=[first]), 3, access).keep == old
    second = Event(S, "Q2", "assignment", new, new)
    facts = reconstruct(S, history, active=[second])
    result = select(facts, 3, access)
    assert facts.t == 5 and facts.grace == ((1, old),)
    assert result.keep == result.pending_delivery == new
    assert result.selected_ranges == old | new
    assert select(facts, 3, Access(S, new, new)).selected_ranges == new

    peer = ("case", "peer")
    empty = reconstruct(peer, [])
    peer_access = Access(peer, shared, shared)
    assert empty.t == 1 and not empty.grace and not select(empty, 3, peer_access).selected_ranges
    inbound = Event(peer, "Q3", "assignment", shared, shared)
    recipient = select(reconstruct(peer, [], active=[inbound]), 3, peer_access)
    assert recipient.selected_ranges == recipient.pending_delivery == shared
    assert not recipient.protected_before and recipient.scope == peer
