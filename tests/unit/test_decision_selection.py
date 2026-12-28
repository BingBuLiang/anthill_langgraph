"""Fixed authoritative events, with independent confirmed-input proofs. No SDK."""

from dataclasses import replace
from json import dumps

import pytest
from test_case_runtime import make_task

from anthill.case.records import CaseRecord
from anthill.context.decision_history import Delivery, Receipt, UnprovenHistory, reconstruct
from anthill.context.decision_selection import (
    Body,
    Group,
    _equivalent,
    classify,
    memory_records,
    select,
)
from anthill.host.history import GENERAL, VERIFIER, record_reply
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

CASE = "case:m2a"
A = "<assessment>A</assessment>"
B = "<assessment>B</assessment>"
P = "<plan>Read</plan>"
G = "<gap> D </gap>"
READ = {"observation": "O1", "purpose": "compare", "lines": [1, 2]}
DENIED = {"outcome": "REJECTED", "reason_code": "REPEAT", "recovery": ["inspect"]}
OK = {"outcome": "EXECUTED", "result": {
    "status": "OK", "observation_id": "O1", "byte_range": [0, 10], "truncated": False,
}}


@pytest.fixture
def store(tmp_path):
    db = SQLiteDomainStore(tmp_path / "decisions.db")
    with db.transaction() as tx:
        tx.create(CaseRecord(case_id=CASE, task=make_task()))
        tx.add_task(CASE, "T0", ())
        for role, hypothesis in ((GENERAL, None), (VERIFIER, "H1")):
            tx.add_instance(CASE, role, fingerprint="test", task_id="T0", hypothesis_id=hypothesis)
    return db


def decision(tx, n, text: str | None = A, reads=(), *, actor="A1", request=None,
             execution="e", finish=True):
    key = f"T{n}"
    tx.claim_turn(CASE, actor, key)
    tx.record(CASE, kind="invoked", actor=actor, turn=key, basis={"execution": execution},
              bindings={"report": request} if request else {})
    calls = [
        {"type": "function", "id": f"{key}-{i}",
         "function": {"name": name, "arguments": dumps(args)}}
        for i, (name, args, _) in enumerate(reads)
    ]
    record_reply(tx, CASE, actor, key, {"role": "assistant", "content": text, "tool_calls": calls})
    receipts = []
    for i, (name, _, result) in reversed(list(enumerate(reads))):
        if result is None:
            continue
        seq = tx.record(CASE, kind="action", actor=actor, turn=key, ordinal=i, name=name, **result)
        receipts.insert(0, Receipt(i, calls[i]["id"], seq))
    if finish:
        tx.end_turn(CASE, key)
    return Delivery((CASE, actor), key, f"input-{key}", tuple(receipts), text, "unchanged")


def read(args=READ, result=DENIED):
    return "read_observation", args, result


def choose(tx, proofs=(), actor="A1", *, boundaries=(), **kw):
    history = reconstruct(tx, CASE, actor, deliveries=proofs, boundaries=boundaries)
    ids = {t.turn for t in history.turns}
    kw.setdefault("authorized", ids)
    kw.setdefault("revisions", dict.fromkeys(ids, "v1"))
    return select(history, **kw)


@pytest.mark.parametrize("text", [
    "only if " + A, A + "!", "```" + A + "```", A + A, "<gap> \n </gap>",
    "<assessment>" + G + "</assessment>", "<assessment>X", "<plan x='1'>X</plan>",
    "<gap><plan>x</gap></plan>", "<Assessment>A</Assessment>",
])
def test_whole_content_or_nothing(text):
    assert classify(text) is None
    assert classify(" \n" + G + P + A) == Body("A", " D ", "Read")


def test_v01_plain_and_ambiguous(store):
    with store.transaction() as tx:
        for i in range(100):
            decision(tx, i, str(i))
        choice = choose(tx)
        assert choice.h == ("T96", "T97", "T98", "T99") and not choice.m
        proofs = [decision(tx, i, text, [read()]) for i, text in enumerate(
            ["plain", "plain", "if " + A, "if " + A, None, "", " ", " "], 100)]
        choice = choose(tx, proofs, h=6)
        assert choice.units == 108
        assert choice.h == ("T102", "T103", "T104", "T105", "T106", "T107")
        assert not choice.m


def test_v02_parallel_split_joint_and_incomplete(store):
    with store.transaction() as tx:
        d = decision(tx, 1, A + P, [read(result=OK), read()])
        first = replace(d, receipts=d.receipts[:1])
        second = replace(d, receipts=d.receipts[1:], content=None, attempt="other")
        partial = choose(tx, [first])
        assert partial.units == 1 and partial.h == partial.protected == ("T1",)
        assert not partial.m and partial.latest is None
        split, = reconstruct(tx, CASE, "A1", deliveries=[first, second]).turns
        assert split.ready and not split.jointly_delivered
        assert [a["outcome"] for a in split.actions] == ["EXECUTED", "REJECTED"]
        joint, = reconstruct(tx, CASE, "A1", deliveries=[d]).turns
        assert joint.jointly_delivered and not joint.deliveries[0].consumption_opportunity
        plan_only = replace(d, receipts=(), attempt="plan")
        receipts_only = replace(d, content=None, consumption_opportunity=True)
        separate, = reconstruct(tx, CASE, "A1", deliveries=[plan_only, receipts_only]).turns
        assert separate.ready and not separate.jointly_delivered
        decision(tx, 2, G, [read(result=None)], finish=False)
        incomplete = choose(tx, [d])
        assert incomplete.protected == ("T2",)
        assert incomplete.units == 1 and incomplete.h == ("T1",)
        assert not incomplete.m


@pytest.mark.parametrize("change", [
    "order", "purpose", "plan", "range", "reason", "recovery", "source", "execution",
    "first", "increment", "restore", "unknown", "other_tool", "extra", "equivalent",
])
def test_v03_compare_whole_batch(store, change):
    with store.transaction() as tx:
        batch: list[tuple[str, dict, dict]] = [
            read(result=OK), read({**READ, "observation": "O2"}),
        ]
        d1 = decision(tx, 1, A + P, batch)
        if change == "order":
            batch.reverse()
        if change == "purpose":
            batch[0] = read({**READ, "purpose": "compare "}, OK)
        if change == "range":
            batch[0] = read(result={**OK, "result": {**OK["result"], "byte_range": [0, 9]}})
        if change in {"reason", "recovery", "extra"}:
            field = "reason_code" if change == "reason" else change
            batch[1] = read(batch[1][1], {**DENIED, field: "changed"})
        if change == "other_tool":
            batch[1] = ("read_cli", READ, DENIED)
        if change == "equivalent":
            batch[0] = read(dict(reversed(list(READ.items()))), OK)
        d2 = decision(tx, 2, A + (P if change != "plan" else "<plan>Other</plan>"), batch,
                      execution="e2" if change == "execution" else "e")
        if change in {"first", "increment", "restore", "unknown"}:
            d1 = replace(d1, material=None if change == "unknown" else change)
        revisions = {"T1": "v1", "T2": "v2" if change == "source" else "v1"}
        choice = choose(tx, [d1, d2], revisions=revisions)
        assert choice.units == 2 and choice.h == ("T1", "T2")
        assert not choice.protected and not choice.m and choice.latest is None
        decision(tx, 3, P)
        older = choose(tx, [d1, d2], revisions=revisions, h=1)
        expected = (
            [(("T1",), A), (("T2",), A)] if change == "execution" else [(("T2",), A)]
        )
        assert [(g.occurrences, g.assessment) for g in older.m] == expected
        assert older.latest == older.m[-1]


def test_v04_v05_exclude_h_and_authorize_before_windowing(store):
    with store.transaction() as tx:
        for i, text in enumerate([A, P, None, "plain", A + P, B, A], 1):
            decision(tx, i, text)
        choice = choose(tx, m=2)
        assert choice.h == ("T4", "T5", "T6", "T7")
        # T1 and T5 now coalesce into one run reaching H, so M excludes the whole run.
        assert not choice.m
        choice = choose(tx, authorized={"T1", "T5", "T7"})
        assert [g.occurrences for g in choice.m] == [("T1",)]
        decision(tx, 8, G + A)
        decision(tx, 9, A + G)
        decision(tx, 10, G)
        assert [g.occurrences for g in choose(tx, m=2).m] == [("T5",), ("T6",)]
        for i in range(11, 16):
            decision(tx, i, P)
        choice = choose(tx, authorized={"T1", "T5", "T7"})
        assert [g.occurrences for g in choice.m] == [("T1",), ("T5",), ("T7",)]
        assert [g.assessment for g in choose(tx, authorized={"T1", "T6", "T7"}, m=2).m] == [B, A]
        assert [(g.key, g.assessment, g.gap) for g in choose(tx, m=4).m] == [
            (("T8", 0), None, G), (("T8", 1), A, None),
            (("T9", 0), A, G), (("T10", 0), None, G),
        ]
        denied = choose(tx, authorized=set())
        assert not denied.m and denied.latest is None
        assert denied.h == ("T12", "T13", "T14", "T15")


@pytest.mark.parametrize(("text", "expected"), [
    pytest.param(A + B + G, [(A, None), (B, G)], id="AAG"),
    pytest.param(A + G + "<gap>E</gap>", [(A, G), (None, "<gap>E</gap>")], id="AGG"),
    pytest.param(G + A, [(None, G), (A, None)], id="GA"),
    pytest.param(A + G + B + G, [(A, G), (B, G)], id="AGAG"),
    pytest.param(A + A, [(A, None), (A, None)], id="AA"),
    pytest.param(G + G, [(None, G), (None, G)], id="GG"),
    pytest.param(A + G + P, [(A, G)], id="AGP"),
    pytest.param(A + P + G, [(A, None), (None, G)], id="APG"),
    pytest.param(A + " note " + G, [(A, None), (None, G)], id="intervening-text"),
    pytest.param(A + "<gap></gap>" + G, [(A, None), (None, G)], id="empty-between"),
    pytest.param("before " + A + " \n\t" + G + " after", [(A, G)], id="whitespace"),
    pytest.param("<Assessment> A\n</Assessment><GAP> D </GAP>",
                 [("<Assessment> A\n</Assessment>", "<GAP> D </GAP>")], id="case"),
    pytest.param("<assessment></assessment><gap> \n </gap>" + P, [], id="empty"),
    pytest.param("<assessment>broken" + G + B + "<gap>unfinished",
                 [(None, G), (B, None)], id="incomplete"),
    pytest.param("</gap><gap>bad</assessment>" + A, [(A, None)], id="mismatched"),
    pytest.param(A + G + A + G, [(A, G), (A, G)], id="duplicate-pair"),
])
def test_memory_scans_intact_xml_in_original_order(store, text, expected):
    with store.transaction() as tx:
        decision(tx, 1, text)
        decision(tx, 2, A + G)
        turn, _ = reconstruct(tx, CASE, "A1").turns
        choice = choose(tx, h=1)
        assert choice.h == ("T2",) and choice.units == 2
        assert choice.m == choice.current and not choice.prior
        records = tuple(memory_records(turn))
        assert [(g.key, g.occurrences, g.assessment, g.gap) for g in records] == [
            (("T1", i), ("T1",), assessment, gap)
            for i, (assessment, gap) in enumerate(expected)
        ]
        while records and (records[-1].assessment, records[-1].gap) == (A, G):
            records = records[:-1]
        merged = []
        for group in records:
            if merged and _equivalent(merged[-1], group):
                merged[-1] = group
            else:
                merged.append(group)
        assert choice.m == tuple(merged)
        assert choice.latest == (merged[-1] if merged else None)


@pytest.mark.parametrize(("previous", "current", "merged"), [
    (("A1", "G1"), ("A1", "G1"), True),
    (("A1", "G1"), ("A1\n", "G1"), True),
    (("A1", None), ("A1", None), True),
    ((None, "G1"), (None, "G1"), True),
    (("A1", None), ("A1", "  "), True),
    (("A1", "G1"), ("A1", None), False),
    (("A1", "G1"), ("A1", "G2"), False),
    (("A1", "G1"), ("A2", "G1"), False),
    (("A1\r\nB", "G1"), ("A1\nB", "G1"), True),
    ((" A1 ", "G1"), ("A1", "G1"), True),
    ((None, "G1"), ("A1", "G1"), False),
    ((None, None), (None, None), False),
    ((None, None), ("  ", "\n"), False),
])
def test_memory_equivalence_normalizes_comparison_fields(previous, current, merged):
    def group(assessment, gap):
        return Group(None, assessment, gap, ("T1",), 0)
    assert _equivalent(group(*previous), group(*current)) is merged


def test_default_m_evicts_only_oldest_record_without_renumbering(store):
    with store.transaction() as tx:
        decision(tx, 1, A + B + G)
        for i in range(2, 21):
            decision(tx, i, f"<gap>{i}</gap>")
        choice = choose(tx)
        assert choice.h == ("T17", "T18", "T19", "T20")
        assert [(g.key, g.occurrences, g.assessment, g.gap) for g in choice.m] == [
            *[((f"T{i}", 0), (f"T{i}",), None, f"<gap>{i}</gap>") for i in range(9, 17)],
        ]


def test_protection_and_authorization_filter_whole_turns_before_m_limit(store):
    with store.transaction() as tx:
        proofs = [decision(tx, i, text, [read()]) for i, text in enumerate(
            [A, G, A + A, B + B, G + G, A + G, B], 1)]
        choice = choose(tx, proofs[:2] + proofs[3:], h=1, m=3, forced={"T4", "T7"},
                        authorized={"T1", "T2", "T3", "T4", "T6", "T7"})
        assert choice.units == 7 and choice.h == ("T7",)
        assert choice.protected == ("T3", "T4", "T7")
        assert [(g.key, g.assessment, g.gap) for g in choice.m] == [
            (("T1", 0), A, None), (("T2", 0), None, G), (("T6", 0), A, G),
        ]
        with pytest.raises(UnprovenHistory, match="Unknown protected turn"):
            choose(tx, proofs, forced={"T8"})


def assign(tx, rid, version):
    tx.add_message(CASE, rid, "REQUEST", "A1", "A2", {"hypothesis": version})
    tx.open_request(CASE, rid, "A1", "A2")
    tx.record(CASE, actor="A1", kind="action", turn="send-" + rid, name="request",
              outcome="ACCEPTED", request_id=rid, ordinal=0)


@pytest.mark.parametrize("version", ["H1@1", "H1@2"])
def test_v06_v07_v11_queued_then_activated(store, version):
    with store.transaction() as tx:
        assign(tx, "Q1", "H1@1")
        for i in range(1, 15):
            decision(tx, i, f"<gap>{i}</gap>", actor="A2", request="Q1")
        assign(tx, "Q2", version)
        report = ("report", {"request_id": "Q1"}, {"outcome": "ACCEPTED", "request_id": "Q1"})
        d = decision(tx, 15, A, [report],
                     actor="A2", request="Q1")
        latest = choose(tx, actor="A2", h=5, m=15).latest
        assert latest and latest.task.request == "Q1"
        tx.close_request(CASE, "Q1", "A2")
        choice = choose(tx, actor="A2", h=5, m=15)
        assert choice.units == 0 and not choice.h and choice.latest is None
        assert choice.m == choice.prior and not choice.current
        assert [g.key for g in choice.prior] == [(f"T{i}", 0) for i in range(1, 15)]
        assert choice.protected == ("T15",) and choice.prior[-1].task.version == "H1@1"
        for i, text in enumerate([A, B, G, A, B], 16):
            decision(tx, i, text, actor="A2", request="Q2")
        choice = choose(tx, [d], "A2", h=5, m=15)
        assert choice.units == 5 and choice.m == choice.prior
        assert [g.key for g in choice.prior] == [(f"T{i}", 0) for i in range(1, 16)]
        assert not choice.current and choice.latest is None
        assert choice.h == ("T16", "T17", "T18", "T19", "T20")
        assert not choice.protected
        for i in range(21, 31):
            decision(tx, i, f"<gap>{i}</gap>", actor="A2", request="Q2")
        mixed = choose(tx, [d], "A2", h=5, m=15)
        assert mixed.units == 15 and mixed.h == ("T26", "T27", "T28", "T29", "T30")
        assert mixed.m == mixed.prior + mixed.current
        assert [g.key for g in mixed.prior] == [(f"T{i}", 0) for i in range(11, 16)]
        assert [g.key for g in mixed.current] == [(f"T{i}", 0) for i in range(16, 26)]
        assert mixed.latest == mixed.current[-1] and mixed.latest.task.version == version
        assert mixed.latest.task.request == "Q2"
        for i in range(31, 36):
            decision(tx, i, P, actor="A2", request="Q2")
        full = choose(tx, [d], "A2", h=5, m=15)
        assert not full.prior and len(full.current) == 15
        assert [g.key for g in full.m] == [(f"T{i}", 0) for i in range(16, 31)]
        with pytest.raises(UnprovenHistory):
            choose(tx, [replace(d, scope=(CASE, "A1"))], "A2")


def test_authorized_prior_requires_same_hypothesis_and_task(store):
    with store.transaction() as tx:
        assign(tx, "Q1", "H1@1")
        decision(tx, 1, A, actor="A2", request="Q1")
        tx.close_request(CASE, "Q1", "A2")
        assign(tx, "Q2", "H1@2")
        history = reconstruct(tx, CASE, "A2")
        prior, = history.turns
        assert [g.key for g in choose(tx, actor="A2").prior] == [("T1", 0)]
        assert not choose(tx, actor="A2", authorized=set()).m
        for task in (replace(prior.task, hypothesis_id="H2", version="H2@1"),
                     replace(prior.task, task_id="other")):
            other = replace(history, turns=(replace(prior, task=task),))
            assert not select(other, authorized={"T1"}, revisions={"T1": "v1"}).m


def test_v18_formal_first_delivery_only(store):
    with store.transaction() as tx:
        proofs = [decision(tx, 1, A, [read()])]
        tx.add_message(CASE, "Q1", "REQUEST", "A1", "A2", {"hypothesis": "H1@1"})
        tx.add_message(CASE, "M1", "REPORT", "A2", "A1", {}, request_id="Q1")
        seq = tx.record(CASE, kind="message", actor="A2", message_id="M1")
        tx.enqueue(CASE, "A1", seq)
        tx.claim_turn(CASE, "A1", "retry")
        tx.record(CASE, kind="invoked", actor="A1", turn="retry", selected=[seq])
        tx.confirm(CASE, "A1", "retry", [seq])
        tx.record(CASE, kind="delivery", actor="A1", turn="retry", confirmed=[seq])
        tx.record(CASE, kind="model_failure", actor="A1", turn="retry")
        tx.end_turn(CASE, "retry")
        for i in range(2, 12):
            tx.claim_turn(CASE, "A1", f"retry-{i}")
            tx.record(CASE, kind="invoked", actor="A1", turn=f"retry-{i}", selected=[seq])
            tx.record(CASE, kind="model_failure", actor="A1", turn=f"retry-{i}")
            tx.end_turn(CASE, f"retry-{i}")
            tx.record(CASE, kind="ledger", actor="A1")
            proofs.append(decision(tx, i, A, [read()]))
        choice = choose(tx, proofs)
        assert choice.units == 11 and choice.h == ("T8", "T9", "T10", "T11")
        # Later identical assessment-only records merge into the H-covered run.
        assert [g.occurrences for g in choice.m] == [("T1",)]
        assert choice.latest == choice.m[-1] and choice.latest.occurrences == ("T1",)
        history = reconstruct(tx, CASE, "A1", deliveries=proofs)
        assert [t.turn for t in history.turns if t.boundary] == ["T2"]
        bounded = choose(tx, proofs, boundaries={"T5"})
        assert bounded.h == choice.h
        assert [g.occurrences for g in bounded.m] == [("T1",), ("T4",)]


def test_v19_out_of_order_then_restart(store):
    with store.transaction() as tx:
        proofs = [decision(tx, i, A, [read()]) for i in range(1, 4)]
        choice = choose(tx, proofs[::2])
        assert choice.units == 3 and choice.h == ("T1", "T2", "T3")
        assert choice.protected == ("T2",) and not choice.m and choice.latest is None
        completed = choose(tx, proofs)
        assert completed == replace(choice, protected=())
    with SQLiteDomainStore(store.path).transaction(write=False) as tx:
        assert choose(tx, [proofs[0], proofs[2], proofs[1]]) == completed


def test_long_repeat_keeps_all_refusals(store):
    with store.transaction() as tx:
        for i in range(1, 6):
            decision(tx, i, f"<assessment>{i}</assessment>")
        proofs = [decision(tx, i, P, [read()]) for i in range(6, 21)]
        before = choose(tx, proofs[:-1])
        after = choose(tx, proofs)
        assert before.h == after.h == ("T17", "T18", "T19", "T20")
        assert before.protected == ("T20",) and not after.protected
        assert before.units == after.units == 20 and len(before.m) == len(after.m) == 5
        assert before.m == after.m
        assert [g.key for g in after.m] == [(f"T{i}", 0) for i in range(1, 6)]
        assert len(list(tx.actor_events(CASE, "A1", kinds=("action",)))) == 15


@pytest.mark.parametrize("fault", ["wrong_id", "wrong_sequence", "duplicate", "other_case"])
def test_invalid_delivery_cannot_complete_another_action(store, fault):
    with store.transaction() as tx:
        d = decision(tx, 1, A, [read()])
        r, = d.receipts
        bad = {
            "wrong_id": replace(d, receipts=(replace(r, call_id="unrelated"),)),
            "wrong_sequence": replace(d, receipts=(replace(r, action_sequence=999),)),
            "duplicate": replace(d, receipts=(r, r)),
            "other_case": replace(d, scope=("other", "A1")),
        }[fault]
        with pytest.raises(UnprovenHistory, match="receipt|proof"):
            choose(tx, [bad])


def test_missing_action_in_finished_batch_blocks_reconstruction(store):
    with store.transaction() as tx:
        decision(tx, 1, A, [read(result=None)])
        with pytest.raises(UnprovenHistory, match="Missing terminal"):
            choose(tx)


def test_never_fill_missing_binding_from_active_request(store):
    with store.transaction() as tx:
        assign(tx, "Q1", "H1@1")
        decision(tx, 1, A, actor="A2")
        with pytest.raises(UnprovenHistory, match="Missing active assignment"):
            choose(tx, actor="A2")


def test_redelegation_after_failure_and_no_cross_instance_reuse(store):
    with store.transaction() as tx:
        assign(tx, "Q1", "H1@1")
        decision(tx, 1, A, actor="A2", request="Q1")
        tx.close_request(CASE, "Q1", "A2")
        assert not choose(tx, actor="A2").m
        assign(tx, "Q2", "H1@1")
        decision(tx, 2, A, actor="A2", request="Q2")
        choice = choose(tx, actor="A2", forced={"T1"})
        assert choice.h == ("T2",) and choice.protected == ("T1",)
        assert not choice.m and choice.latest is None
        for i in range(3, 8):
            decision(tx, i, P, actor="A2", request="Q2")
        assert [g.task.request for g in choose(tx, actor="A2").m] == ["Q1", "Q2"]
        forced = choose(tx, actor="A2", forced={"T1"})
        assert [g.key for g in forced.m] == [("T2", 0)]
        actor = tx.add_instance(CASE, VERIFIER, fingerprint="test", task_id="T0",
                                hypothesis_id="H2")
        assert not choose(tx, actor=actor).m


def test_unproven_material_unknown_source_or_missing_receipt_never_fold(store):
    with store.transaction() as tx:
        proofs = [decision(tx, n, A, [read()]) for n in range(1, 4)]
        tx.record(CASE, kind="material_delivered", actor="A1", turn="T3", refs=["O1"])
        history = reconstruct(tx, CASE, "A1")
        assert history.turns[0].unconfirmed == (0,)
        assert choose(tx).protected == ("T1", "T2", "T3")
        assert choose(tx, proofs, revisions={}).h == ("T1", "T2", "T3")
        assert choose(tx, proofs, forced={"T1"}).protected == ("T1",)
        assert choose(tx, proofs).h == ("T1", "T2", "T3")
        for h, m in [(0, 1), (1, -1), (True, 1)]:
            with pytest.raises(ValueError):
                choose(tx, proofs, h=h, m=m)


def test_only_original_assistant_body_and_exact_group_identity(store):
    with store.transaction() as tx:
        proof = decision(tx, 1, G, [read({**READ, "purpose": A}, {**DENIED, "guidance": B})])
        decision(tx, 2, "<assessment>x < y</assessment>")
        decision(tx, 3, "<assessment>x < y </assessment>")
        for n in range(4, 103):
            decision(tx, n, P)
        choice = choose(tx)
        assert choice.protected == ("T1",) and choice.units == 102
        assert choice.h == ("T99", "T100", "T101", "T102")
        confirmed = choose(tx, [proof])
        assert choice.m == confirmed.m[1:]
        assert [(g.assessment, g.gap) for g in confirmed.m] == [
            (None, G), ("<assessment>x < y</assessment>", None),
            ("<assessment>x < y </assessment>", None),
        ]


def test_no_crossing_a_non_equivalent_or_unknown_read(store):
    with store.transaction() as tx:
        proofs = [decision(tx, n, A, [read({**READ, "purpose": purpose})])
                  for n, purpose in enumerate(["a", "b", "a", "b", "b"], 1)]
        assert choose(tx, proofs).h == ("T2", "T3", "T4", "T5")
        assert choose(tx, proofs, revisions={"T5": "v1"}).units == 5
        assert choose(tx, proofs, boundaries={"T5"}).units == 5
        assert not choose(tx, proofs).m
        assert not choose(tx, proofs, h=1).m
