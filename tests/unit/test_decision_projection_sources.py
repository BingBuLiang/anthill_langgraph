"""Provenance and whole-group validation for fixed M2-B selections."""

from dataclasses import replace

import pytest
from test_decision_selection import CASE, A, G, assign, decision
from test_decision_selection import store as store

from anthill.context.decision_history import reconstruct
from anthill.context.decision_projection import (
    Decisions,
    check_pending_saves,
    investigation,
    prepare,
)
from anthill.context.decision_selection import select
from anthill.contracts.errors import ContractViolation, PermissionDenied


def test_old_request_metadata_stays_with_its_occurrence(store):
    with store.transaction() as tx:
        assign(tx, "Q1", "H1@1")
        decision(tx, 1, A + G, actor="A2", request="Q1")
        tx.close_request(CASE, "Q1", "A2")
        assign(tx, "Q2", "H1@2")
        decision(tx, 2, A + G, actor="A2", request="Q2")
        history = reconstruct(tx, CASE, "A2")
        ids = frozenset({"T1", "T2"})
        selected = select(history, authorized=ids, revisions={})
        fixed = Decisions(history, selected, ids)
        native = prepare(tx, history.current.scope, fixed, ())
        fields, coverage = investigation(fixed, native)
        assert not coverage.covered and coverage.independent == {("T1", 0)}
        assert fields["investigation_memory"] == [{
            "turn": "T1", "request_id": "Q1", "hypothesis": "H1@1", "assessment": A, "gap": G,
        }]
        assert "last_assessment_and_gap" not in fields
        assert "独立验证" in fields["investigation_guidance"]
        held = replace(
            fixed, selection=select(history, authorized=ids, revisions={}, forced={"T1"})
        )
        replies = prepare(tx, history.current.scope, held, {"T1"})
        fields, coverage = investigation(held, replies)
        assert not coverage.covered and "investigation_memory" not in fields
        assert fields["prior_interactions"] == [{
            "turn": "T1", "request_id": "Q1", "hypothesis": "H1@1", "assistant_position": 1,
        }]
        with pytest.raises(ContractViolation, match="PARTIAL_GROUP"):
            bad = replace(selected.prior[0], gap=None)
            invalid = replace(selected, m=(bad,), prior=(bad,))
            investigation(replace(fixed, selection=invalid), native)
        with pytest.raises(PermissionDenied):
            investigation(replace(fixed, authorized=frozenset({"T2"})), native)
        tx.close_request(CASE, "Q2", "A2")
        with pytest.raises(PermissionDenied):
            prepare(tx, history.current.scope, fixed, ())


def test_omission_cannot_split_groups_or_promote_a_predecessor(store):
    with store.transaction() as tx:
        decision(tx, 1, A + A + G)
        decision(tx, 2, G)
        history = reconstruct(tx, CASE, "A1")
        ids = frozenset({"T1", "T2"})
        choice = select(history, authorized=ids, revisions={}, h=1)
        fixed = Decisions(history, choice, ids, omissions=((("T1", 1), "6C"),))
        fields, coverage = investigation(fixed, {})
        assert coverage.omitted == {("T1", 1)} and coverage.independent == {("T1", 0)}
        assert fields["investigation_memory"] == [{"turn": "T1", "assessment": A}]
        assert choice.latest == choice.m[1]
        with pytest.raises(ContractViolation, match="SOURCE_MISMATCH"):
            investigation(fixed, {"T1": {"content": A + A + G}})
        with pytest.raises(ContractViolation, match="SOURCE_MISMATCH"):
            forged = replace(choice.m[0], occurrences=("missing",))
            groups = (forged, choice.m[1])
            forged_choice = replace(choice, m=groups, current=groups)
            investigation(Decisions(history, forged_choice, ids | {"missing"}), {})


def test_no_call_plan_and_mandatory_save_receipt(store):
    with store.transaction() as tx:
        text = A + "<plan>Still only an intention</plan>"
        decision(tx, 1, text)
        save = ("save_diagnosis", {}, {"outcome": "EXECUTED", "result": "R1"})
        proof = decision(tx, 2, G, [save])
        decision(tx, 3, A)
        history = reconstruct(tx, CASE, "A1", deliveries=[proof])
        ids = frozenset({"T1", "T2", "T3"})
        choice = select(history, authorized=ids, revisions={})
        fixed = Decisions(history, choice, ids)
        native = prepare(tx, history.current.scope, fixed, ())
        assert native["T1"]["content"] == text
        native["T2"]["tool_calls"][0]["function"]["arguments"] = "changed"
        assert history.turns[1].message["tool_calls"][0]["function"]["arguments"] == "{}"
        notices = [{"result_ref": "R1"}]
        check_pending_saves(fixed, native, notices)
        with pytest.raises(ContractViolation, match="PENDING_SAVE"):
            check_pending_saves(fixed, {"T3"}, notices)


def test_memory_run_equivalence_normalizes_without_rewriting_source(store):
    with store.transaction() as tx:
        texts = [
            "<gap>G1\r\nX</gap>",
            "<gap>G1\nX</gap>",
            "<assessment>Only</assessment>",
            "<assessment>Only</assessment>",
            "<assessment>Other</assessment>",
        ]
        for i, text in enumerate(texts, 1):
            decision(tx, i, text)
        history = reconstruct(tx, CASE, "A1")
        ids = frozenset(f"T{i}" for i in range(1, 6))
        choice = select(history, authorized=ids, revisions={}, h=1)
        fixed = Decisions(history, choice, ids)
        native = prepare(tx, history.current.scope, fixed, ())
        fields, _ = investigation(fixed, native)
        assert fields["investigation_memory"] == [
            {"first_turn": "T1", "turn": "T2", "gap": "<gap>G1\nX</gap>"},
            {"first_turn": "T3", "turn": "T4", "assessment": "<assessment>Only</assessment>"},
        ]


def test_unfinished_protection_does_not_authorize_incomplete_messages(store):
    with store.transaction() as tx:
        decision(tx, 1, A, [("wait", {}, None)], finish=False)
        history = reconstruct(tx, CASE, "A1")
        ids = frozenset({"T1"})
        choice = select(history, authorized=ids, revisions={})
        fixed = Decisions(history, choice, ids)
        assert choice.protected == ("T1",)
        assert not choice.h and not choice.m
        assert prepare(tx, history.current.scope, fixed, ()) == {}


def test_runs_keep_exact_transitions_across_tool_only_turns(store):
    with store.transaction() as tx:
        pair = A + G
        other = "<assessment>B</assessment>"
        changed = "<gap>D</gap>"
        decision(tx, 1, pair)
        proof = decision(tx, 2, None, [("wait", {}, {"outcome": "EXECUTED"})])
        for i, text in enumerate([pair, A + changed, other + changed, pair, pair, "end"], 3):
            decision(tx, i, text)
        history = reconstruct(tx, CASE, "A1", deliveries=[proof])
        ids = frozenset(t.turn for t in history.turns)
        choice = select(history, authorized=ids, revisions={}, h=1)
        fixed = Decisions(history, choice, ids)
        native = prepare(tx, history.current.scope, fixed, ())
        fields, _ = investigation(fixed, native)
        assert fields["investigation_memory"] == [
            {"first_turn": "T1", "turn": "T3", "assessment": A, "gap": G},
            {"turn": "T4", "assessment": A, "gap": changed},
            {"turn": "T5", "assessment": other, "gap": changed},
            {"first_turn": "T6", "turn": "T7", "assessment": A, "gap": G},
        ]
        assert "last_assessment_and_gap" not in fields
        cut = replace(fixed, omissions=((("T7", 0), "6C"),))
        assert investigation(cut, native)[0]["last_assessment_and_gap"] == {
            "turn": "T7", "assessment": A, "gap": G,
        }
        assert "last_assessment_and_gap" not in investigation(
            replace(cut, omit_last=True), native
        )[0]
        for boundary, authorized in [({"T2"}, ids), (set(), ids - {"T2"})]:
            split = reconstruct(tx, CASE, "A1", deliveries=[proof], boundaries=boundary)
            selected = select(split, authorized=authorized, revisions={}, h=1)
            assert [g.key for g in selected.m[:2]] == [("T1", 0), ("T3", 0)]
