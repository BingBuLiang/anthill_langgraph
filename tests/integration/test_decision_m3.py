"""Independent expectations for the M2-A/B/C pipeline, without model calls."""

import json
from dataclasses import replace
from functools import partial

import pytest
from test_decision_capacity import CASE, Offline
from test_decision_projection import wire

from anthill.context.decision_projection import investigation, prepare
from anthill.context.decision_selection import select
from anthill.context.projection import load_context, model_input
from anthill.host.exceptions import ModelCallFailed
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


def baseline(host, tx):
    return load_context(
        tx,
        CASE,
        host.actor,
        host.roles,
        host.hooks["authorize"],
        host.hooks["resolve"],
        partial(host.project, decision_source=None),
    )


def check_memory(projection, messages, expected):
    assert "current_investigation" not in projection
    assert messages[0]["role"] == "system" and messages[-1]["role"] == "user"
    assert "investigation_memory" not in messages[-1]["content"]
    assert "current_investigation" not in messages[-1]["content"]
    users = [i for i, message in enumerate(messages) if message["role"] == "user"]
    if expected:
        assert projection["investigation_memory"] == expected
        assert users == [1, len(messages) - 1]
        assert json.loads(messages[1]["content"]) == {
            "notice": projection["investigation_guidance"], "investigation_memory": expected,
        }
        assert "investigation_guidance" not in messages[-1]["content"]
    else:
        assert "investigation_memory" not in projection
        assert users == [len(messages) - 1]


@pytest.mark.parametrize("confirmed", [14, 15])
async def test_twenty_finished_turns_advance_independently_of_confirmation(
    tmp_path, monkeypatch, confirmed
):
    texts = [f"<assessment>{n}</assessment>" for n in range(1, 6)] + [None] * 15
    host = Offline(tmp_path / "case.db", texts, reads=range(5, 20))
    host.inputs = replace(host.inputs, deliveries=tuple(host.proofs[:confirmed]))
    with host.store.transaction() as tx:
        journal = tx.diagnosis_events(CASE)
        before = baseline(host, tx)
        initial = host.load(tx)
        adapted = host.fit(tx, initial, host.measure)
        rev = adapted["projection"]["source_revision"]
        choice = rev.decisions.selection
        assert choice.units == 20
        assert choice.h == tuple(f"turn{i}" for i in range(16, 20))
        assert choice.protected == (("turn19",) if confirmed == 14 else ())
        keys = [(f"turn{i}", 0) for i in range(5)]
        assert [g.key for g in choice.m] == keys
        assert rev.coverage.independent == set(keys) and not rev.coverage.omitted
        assert adapted["repetition_feedback"] == before["repetition_feedback"]
        assert adapted["repetition_feedback"]["count"] == 15
        assert tx.diagnosis_events(CASE) == journal
        assert sum(e.get("outcome") == "REJECTED" for e in journal) == 15
        host.validate(tx, adapted)
    body = await wire(monkeypatch, model_input(adapted))
    ids = [m["tool_call_id"] for m in body["messages"] if m["role"] == "tool"]
    assert ids == [f"id-turn{i}" for i in range(16, 20)]
    check_memory(
        adapted["projection"],
        body["messages"],
        [{"turn": f"T{i + 1}", "assessment": texts[i]} for i in range(5)],
    )


@pytest.mark.parametrize(
    "texts,reads,expected",
    [
        ([f"ordinary {i}" for i in range(100)], (), list(range(96, 100))),
        ([None] * 15, range(15), list(range(11, 15))),
        (["<gap>unchanged</gap>"] + [None] * 100, range(1, 101), list(range(97, 101))),
    ],
)
async def test_default_sdk_history(tmp_path, monkeypatch, texts, reads, expected):
    host = Offline(tmp_path / "case.db", texts, reads=reads)
    # Keep the pure-action sequence distinct from the strict duplicate scenario.
    revisions = {} if len(texts) == 101 else host.inputs.revisions
    host.inputs = replace(host.inputs, deliveries=tuple(host.proofs), revisions=revisions)
    with host.store.transaction() as tx:
        context = host.load(tx)
        result = host.fit(tx, context, host.measure)
        revision = result["projection"]["source_revision"]
        assert [k for k, _ in revision["units"]] == [f"turn{i}" for i in expected]
        assert len(revision.decisions.history.turns) == len(texts)
        assert len(revision.decisions.selection.m) == int(len(texts) == 101)
        assert len(list(tx.actor_events(CASE, host.actor, kinds=("action",)))) == len(reads)
        host.validate(tx, result)
    body = await wire(monkeypatch, model_input(result))
    replies = [m for m in body["messages"] if m["role"] == "assistant"]
    assert [r.get("content") for r in replies] == [texts[i] for i in expected]
    records = [{"turn": "T1", "gap": texts[0]}] if len(texts) == 101 else []
    check_memory(result["projection"], body["messages"], records)


async def test_last_assessment_and_gap_in_final_context(tmp_path, monkeypatch):
    a, g = "<assessment>new</assessment>", "<gap>unknown</gap>"
    text = "<gap>old</gap>" + a + g
    host = Offline(tmp_path / "case.db", [text, "<plan>check</plan>"])
    with host.store.transaction() as tx:
        context = host.load(tx)
        host.validate(tx, context)
    messages = (await wire(monkeypatch, model_input(context)))["messages"]
    assert messages[1]["role"] == "assistant" and messages[1]["content"] == text
    current = json.loads(messages[-1]["content"])["projection"]
    assert "last_assessment_and_gap" not in current


async def test_memory_counts_records_after_exclusions_and_keeps_native_plans(tmp_path, monkeypatch):
    gap = "<gap> same </gap>"
    assessment = "<assessment> A\nB </assessment>"
    plan = "<plan> retain in H </plan>"
    pair = assessment + "\n" + gap
    texts = [gap] * 14 + ["<gap>pending</gap>", pair + pair, "<gap>forced</gap>"]
    texts += [pair + plan] * 5
    host = Offline(tmp_path / "case.db", texts, reads=[14])
    with host.store.transaction() as tx:
        context = host.load(tx)
        rev = context["projection"]["source_revision"]
        choice = rev.decisions.selection
        assert choice.h == tuple(f"turn{i}" for i in range(18, 22))
        assert choice.protected == ("turn14",)
        repeated = [(f"turn{i}", 0) for i in range(8, 14)]
        keys = [*repeated, ("turn15", 1), ("turn16", 0)]
        assert [g.key for g in choice.m] == keys
        assert [g.occurrences for g in choice.m] == [(k,) for k, _ in keys]
        assert rev.coverage.independent == set(keys) and not rev.coverage.omitted
        forced = select(
            rev.decisions.history,
            authorized=host.inputs.authorized,
            revisions=host.inputs.revisions,
            forced=("turn16",),
        )
        assert forced.protected == ("turn14", "turn16") and forced.h == choice.h
        assert [g.key for g in forced.m] == [("turn7", 0), *keys[:-1]]
        host.validate(tx, context)
    body = await wire(monkeypatch, model_input(context))
    records = [{"turn": f"T{i + 1}", "gap": gap} for i in range(8, 14)]
    records.append({"first_turn": "T16", "turn": "T16", "assessment": assessment, "gap": gap})
    records.append({"turn": "T17", "gap": texts[16]})
    check_memory(context["projection"], body["messages"], records)
    replies = [m["content"] for m in body["messages"] if m["role"] == "assistant"]
    assert replies == [texts[14], *texts[18:]]


def test_v04_coverage_is_bounded_by_selected_groups(tmp_path):
    host = Offline(tmp_path / "case.db", [f"<gap>{i}</gap>" for i in range(3)])
    with host.store.transaction() as tx:
        fixed = host.load(tx)["projection"]["source_revision"].decisions
        choice = select(fixed.history, authorized=fixed.authorized, revisions={}, m=2)
        fixed = replace(fixed, selection=choice)
        native = prepare(tx, (CASE, host.actor), fixed, ())
        fields, coverage = investigation(fixed, native)
        assert tuple(native) == ("turn0", "turn1", "turn2")
        assert fields == {}
        assert not choice.m
        assert not coverage.independent and not coverage.omitted


def test_v10_latest_stays_native_and_budget_alone_cannot_evict(tmp_path):
    host = Offline(tmp_path / "case.db", ["unique" * 100, "<gap>latest</gap>"])
    with host.store.transaction() as tx:
        context = host.load(tx)
        context["remaining_budget"] = {"EVIDENCE_ACCESS": 0}
        assert host.fit(tx, context, host.measure) is context
        limit = host.measure(context).size - 1
        assert "last_assessment_and_gap" not in context["projection"]
        result = host.fit(tx, context, lambda c: replace(host.measure(c), byte_limit=limit))
        rev = result["projection"]["source_revision"]
        assert [key for key, _ in rev["units"]] == ["turn1"]
        assert not rev.coverage.independent and not rev.coverage.omitted
        assert not rev.decisions.omissions and "investigation_memory" not in result["projection"]
        with pytest.raises(ModelCallFailed):
            host.fit(tx, result, lambda c: replace(host.measure(c), byte_limit=1))
        host.validate(tx, result)


def test_v13_v19_restart_ledger_and_confirmation_order(tmp_path):
    host = Offline(tmp_path / "case.db", ["<gap>A</gap>"] * 3, reads=range(3))
    first, second, third = host.proofs
    host.inputs = replace(host.inputs, deliveries=(first, third))
    with host.store.transaction() as tx:
        initial = host.load(tx)
        choice = initial["projection"]["source_revision"].decisions.selection
        assert choice.h == ("turn0", "turn1", "turn2")
        assert choice.protected == ("turn1",) and not choice.m
        tx.add_task(CASE, "other", ("CE",))
        tx.ensure_ledger_devices(CASE, "other", ["CE"])
        host.validate(tx, initial)
        assert host.load(tx) == initial
        host.inputs = replace(host.inputs, deliveries=(first, third, second))
        complete = host.load(tx)
        confirmed = complete["projection"]["source_revision"].decisions.selection
        assert confirmed.h == choice.h and not confirmed.protected and not confirmed.m
    with SQLiteDomainStore(host.path).transaction(write=False) as tx:
        host.inputs = replace(host.inputs, deliveries=(first, second, third))
        assert host.load(tx) == complete


async def test_v14_partial_confirmation_and_explicit_restore(tmp_path):
    from anthill.context.decision_history import Delivery, Receipt
    from anthill.context.working_set_facts import read_attempts
    from anthill.infrastructure.storage.sqlite_store import EvidenceSpan

    host = Offline(tmp_path / "case.db", [])
    data = b"xxx\n" * 1024
    host.record(data=data)
    with host.store.transaction() as tx:
        # Only a retained, readable span supplies the recovery proof for step 7.
        tx.retain_span(CASE, EvidenceSpan(
            span_id="E1", observation_id="O1", stream="stdout", start_line=1, end_line=1024,
        ))
    first = await host.call(line_range=[1, 1024])
    key = first["turn"]
    host.inputs = replace(host.inputs, authorized=frozenset({key}))
    with host.store.transaction() as tx:
        initial = host.load(tx)
        limit = host.measure(initial).size - 1200
        split = host.fit(tx, initial, lambda c: replace(host.measure(c), byte_limit=limit))
        host.validate(tx, split)
        rev = split["projection"]["source_revision"]
        assert [cut.step for cut in rev.reductions] == [7]
        [prefix] = rev["presentation"]["resident"]
        stop = prefix[3]
        assert 0 < stop < len(data)
        assert not read_attempts(tx, CASE, host.actor)[-1].actual
        seq = next(
            n for n, e in tx.actor_events(CASE, host.actor, kinds=("action",)) if e["turn"] == key
        )
    restore = await host.call(line_range=[stop // 4 + 1, 1024], presented=split)
    assert restore["outcome"] == "EXECUTED"
    proof = Delivery(
        (CASE, host.actor),
        key,
        restore["turn"],
        (Receipt(0, "call_" + key, seq),),
        material="first",
    )
    host.inputs = replace(
        host.inputs,
        authorized=frozenset({key, restore["turn"]}),
        deliveries=(proof,),
        recoverable=frozenset({key}),
    )
    with host.store.transaction() as tx:
        actual = read_attempts(tx, CASE, host.actor)[-1].actual
        [span] = actual.spans
        assert (span.start, span.end) == (0, stop)
        context = host.load(tx)
        host.validate(tx, context)
        revision = context["projection"]["source_revision"]
        assert len(revision.decisions.history.turns) == 2
        assert revision["presentation"]["resident"] == [
            ["O1", "stdout", 0, len(data), f"window:O1:0:{len(data)}"]
        ]
        assert restore["feedback"]["segments"][0]["text"].encode() == data[stop:]
        assert read_attempts(tx, CASE, host.actor)[-1].actual == actual


@pytest.mark.parametrize("outcome", ["REJECTED", "FAILED"])
def test_feedback_survives_byte_pressure(tmp_path, outcome):
    host = Offline(tmp_path / "case.db", [None] * 15, reads=range(15), read_outcome=outcome)
    host.inputs = replace(host.inputs, deliveries=tuple(host.proofs), revisions={})
    with host.store.transaction() as tx:
        journal = tx.diagnosis_events(CASE)
        expected = baseline(host, tx)["repetition_feedback"]
        assert sum(e.get("outcome") == outcome for e in journal) == 15
        assert expected["count"] == 15
        initial = host.load(tx)
        limit = host.measure(initial).size - 1
        fitted = host.fit(tx, initial, lambda c: replace(host.measure(c), byte_limit=limit))
        assert len(fitted["projection"]["source_revision"]["units"]) < 5
        assert fitted["repetition_feedback"] == initial["repetition_feedback"] == expected
        host.validate(tx, fitted)
        events = tx.diagnosis_events(CASE)
        assert events[:-1] == journal
        assert events[-1]["kind"] == "context_checkpoint"
