"""Offline production-loop checks for Scoping handoff and collaboration."""

import json
import sqlite3
from pathlib import Path

import pytest
from test_p30_nested_resource_budget import READ, SCOPE, ReadEnvironment
from test_ca_a_structural_discovery import ADDRESS, read, run_captures
from test_runtime_evaluation import (
    CASE,
    GDA,
    WAIT,
    diagnose,
)

from anthill.network.tools import new_observation
from anthill.host.loop import scoping_handoff
from anthill.host.budget import BudgetResource as Budget
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

PARTIAL = ("handoff", {"receiver": GDA, "references": []})
INVALID = ("handoff", {"receiver": GDA})


def test_actual_scoping_journal_first_stalls_after_last_new_reads():
    path = Path(".anthill/ctbench/20261215-005839-Q1/state.sqlite3").resolve()
    if not path.is_file():
        pytest.skip("Private Q1 archive unavailable.")
    with sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True) as db:
        journal = [json.loads(value) for value, in db.execute(
            "SELECT payload FROM diagnosis_events ORDER BY sequence"
        )]
    reads = [e["result"] for e in journal if e.get("name") == "read_cli"
             and e.get("result", {}).get("physical_reads")]
    assert len(reads) == 21 and sum(bool(new_observation(r)) for r in reads) == 20
    assert not new_observation(next(r for r in reads if r["cli_status"] == "COMMAND_ERROR"))
    offers = [scoping_handoff(journal[:i], actor=SCOPE) for i, e in enumerate(journal)
              if e["kind"] == "invoked"]
    assert offers[:14] == [None] * 14
    assert offers[14] is None
    notice = {}
    prefix = journal[:[i for i, e in enumerate(journal) if e["kind"] == "invoked"][14]]
    assert scoping_handoff(prefix, actor=SCOPE, notice=notice) is None
    assert notice["remaining_corrections"] == 2


async def test_identical_dynamic_refresh_does_not_reset_stall(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "identical.db")
    env, menus = ReadEnvironment(), []
    submitted = []

    def respond(ctx):
        if ctx["capability"] == GDA:
            return [WAIT]
        if len(menus) in (5, 6):
            assert ctx["stall_feedback"]["remaining_corrections"] == 7 - len(menus)
            assert {"read_cli", "record_topology", "correct_topology"} <= menus[-1]
        if len(menus) <= 6:
            assert "read_cli" in menus[-1]
            return [READ]  # The dynamic adapter permits explicit refresh.
        assert len(menus) == 7 and menus[-1] == {"handoff"}
        assert ctx["handoff"]["reason_code"] == "SCOPING_STALLED"
        return [PARTIAL]

    await diagnose(
        store, monkeypatch, respond, root=SCOPE, environment=env, menus=menus, submitted=submitted,
    )
    cli = next(t["function"] for t in submitted[0]["tools"] if t["function"]["name"] == "read_cli")
    assert "refresh_reason" in cli["parameters"]["properties"]
    assert "static CLI capture" not in cli["description"]
    assert len(env.backend.calls) == 6
    with store.transaction(write=False) as tx:
        assert len(tx.observations(CASE)) == 6


@pytest.mark.parametrize("limit", [3, 5])
async def test_explicit_regular_limit_finishes_first_and_hard_cap_still_wins(
    tmp_path, monkeypatch, limit,
):
    store = SQLiteDomainStore(tmp_path / "hard.db")
    env, menus = ReadEnvironment(), []

    def respond(ctx):
        if len(menus) <= 3:
            assert "read_cli" in menus[-1]
            return [READ]
        assert menus[-1] == {"handoff"}
        return [INVALID]

    result, wires = await diagnose(
        store, monkeypatch, respond, root=SCOPE, menus=menus, environment=env,
        quotas={Budget.LLM_CALL: limit, Budget.LLM_REGULAR_CALL: 3, Budget.NETWORK_READ: 3},
    )
    assert len(env.backend.calls) == 3 and len(wires) == limit
    assert result.termination["reason_code"] == "BUDGET_EXHAUSTED"
    with store.transaction(write=False) as tx:
        [blocked] = [e for e in tx.diagnosis_events(CASE) if e["kind"] == "handoff_blocked"]
        assert blocked["attempts_left"] == 6 - limit
        ledger = tx.budget(CASE)[1]
        assert ledger.used[Budget.LLM_REGULAR_CALL] == 3
        assert ledger.used[Budget.LLM_CALL] == limit and not ledger.reservations


async def test_truncated_handoff_has_two_bounded_corrections(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "truncated.db")
    menus = []

    def respond(ctx):
        if len(menus) == 1:
            return [WAIT]
        if ctx["capability"] == SCOPE:
            assert menus[-1] == {"handoff"}
            assert ctx["handoff"]["attempt"] == len(menus) - 1
            return [PARTIAL]
        return [WAIT]

    def truncate(ctx, payload):
        if len(menus) in (2, 3):
            payload["choices"][0]["finish_reason"] = "length"

    _, wires = await diagnose(store, monkeypatch, respond, root=SCOPE, menus=menus,
                              wire_reply=truncate)
    with store.transaction(write=False) as tx:
        assert tx.handoff_count(CASE) == 1 and len(wires) == 6
        assert sum(e["kind"] == "model_failure" for e in tx.diagnosis_events(CASE)) == 2
        assert tx.budget(CASE)[1].used[Budget.LLM_REGULAR_CALL] == 3


@pytest.mark.parametrize("empty_turns", [1, 2])
@pytest.mark.parametrize("provider_message", [
    {"content": "<plan>Continue exploration.</plan>"},
    {"content": ""},
    {"content": None},
    {},
], ids=["prose", "empty", "null", "absent"])
async def test_no_action_recovery_keeps_scoping_menu(
    tmp_path, monkeypatch, empty_turns, provider_message,
):
    store = SQLiteDomainStore(tmp_path / "no-action.db")
    menus, turns, submitted = [], [], []

    def respond(ctx):
        if ctx["capability"] == GDA:
            if not any(t["capability"] == GDA for t in turns):
                assert ctx["events"][0]["message"]["references"] == ["EXAMPLE"]
            turns.append(ctx)
            return [WAIT]
        turns.append(ctx)
        n = len(turns)
        assert "handoff" not in ctx
        assert {"read_cli", "record_evidence", "record_topology"} <= menus[-1]
        if n <= empty_turns:
            return []
        if n == empty_turns + 1:
            assert ctx["stall_feedback"]["reason_code"] == "NO_ACTION"
            assert ctx["stall_feedback"]["remaining_corrections"] == 3 - empty_turns
            return [read("ip addr")]
        if n == empty_turns + 2:
            assert ctx.get("stall_feedback", {}).get("reason_code") != "NO_ACTION"
            return [("record_evidence", {"observation_id": "O1", "line_ranges": [[1, 1]]})]
        if n == empty_turns + 3:
            return [("record_topology", {"sources": ["E1"], "basis": "observed",
                                         "nodes": [{"id": "EXAMPLE", "type": "device"}]})]
        if n == empty_turns + 4:
            assert ctx["projection"]["topology"]["nodes"]
            return []
        assert n == empty_turns + 5
        assert ctx["projection"]["topology"]["nodes"]
        assert ctx["stall_feedback"]["remaining_corrections"] == 2
        return [("handoff", {"receiver": GDA, "references": ["EXAMPLE"]})]

    def no_action(ctx, payload):
        choice = payload["choices"][0]
        if not choice["message"]["tool_calls"]:
            choice["finish_reason"] = "stop"
            choice["message"] = {"role": "assistant", **provider_message}

    _, _, reads = await run_captures(store, monkeypatch, respond, {"EXAMPLE": {"ip addr": ADDRESS}},
                                     root=SCOPE, menus=menus, wire_reply=no_action, submitted=submitted)
    assert reads == [("EXAMPLE", "ip addr")]
    expected = provider_message.get("content") or ""
    assert any(m == {"role": "assistant", "content": expected}
               for m in submitted[1]["messages"])
    with store.transaction(write=False) as tx:
        assert tx.handoff_count(CASE) == 1
        assert len(tx.observations(CASE)) == 1
        no_actions = [e for e in tx.diagnosis_events(CASE) if e.get("outcome") == "NO_ACTION"]
        assert len(no_actions) == empty_turns + 1
        for event in no_actions:
            _, reply, finished = tx.turn(CASE, event["turn"])
            assert finished
            assert not reply.get("tool_calls")
            assert ("content" in reply) == (provider_message.get("content") is not None)
            assert reply.get("content") == provider_message.get("content")


async def test_three_no_actions_offer_existing_bounded_handoff(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "no-action-exhausted.db")
    menus, scoping = [], []

    def respond(ctx):
        if ctx["capability"] == GDA:
            return [WAIT]
        scoping.append(ctx)
        if len(scoping) <= 3:
            assert "handoff" not in ctx
            assert "read_cli" in menus[-1]
            return []
        assert len(scoping) == 4
        assert menus[-1] == {"handoff"}
        assert ctx["handoff"]["reason_code"] == "NO_ACTION"
        assert ctx["handoff"]["attempt"] == 1
        return [PARTIAL]

    def prose(ctx, payload):
        choice = payload["choices"][0]
        if not choice["message"]["tool_calls"]:
            choice["finish_reason"] = "stop"
            choice["message"] = {"role": "assistant", "content": "<plan>Continue exploration.</plan>"}

    await diagnose(store, monkeypatch, respond, root=SCOPE, environment=ReadEnvironment(),
                   menus=menus, wire_reply=prose)
    with store.transaction(write=False) as tx:
        assert tx.handoff_count(CASE) == 1
        assert not tx.observations(CASE)
        assert sum(e.get("outcome") == "NO_ACTION" for e in tx.diagnosis_events(CASE)) == 3


def test_no_action_corrections_are_derived_from_committed_journal():
    actor = "scoping"
    empty = {"kind": "response", "actor": actor, "outcome": "NO_ACTION"}
    action = {"kind": "response", "actor": actor, "outcome": "ACTIONS"}
    journal = [empty, {**empty, "actor": "other"}, empty]
    for expected, prefix in [(2, journal[:1]), (1, journal), (2, [*journal, action, empty])]:
        notice = {}
        assert scoping_handoff(prefix, actor=actor, notice=notice) is None
        assert notice["remaining_corrections"] == expected
    assert scoping_handoff([*journal, empty], actor=actor) == ("NO_ACTION", 1)
    notice = {}
    assert scoping_handoff([action] * 13 + [empty], actor=actor, notice=notice) is None
    assert notice["remaining_corrections"] == 1
    assert scoping_handoff([action] * 14 + [empty], actor=actor) == ("SCOPING_STALLED", 1)


async def test_no_action_recovery_does_not_extend_regular_budget(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "no-action-budget.db")
    menus = []

    def respond(ctx):
        if ctx["capability"] == GDA:
            return [WAIT]
        if len(menus) == 1:
            return []
        assert menus[-1] == {"handoff"}
        assert ctx["handoff"]["reason_code"] == "REGULAR_CALLS_EXHAUSTED"
        return [PARTIAL]

    def prose(ctx, payload):
        choice = payload["choices"][0]
        if not choice["message"]["tool_calls"]:
            choice["finish_reason"] = "stop"
            choice["message"] = {"role": "assistant", "content": "<plan>Explore.</plan>"}

    await diagnose(store, monkeypatch, respond, root=SCOPE, menus=menus, wire_reply=prose,
                   quotas={Budget.LLM_REGULAR_CALL: 1})
    with store.transaction(write=False) as tx:
        assert tx.handoff_count(CASE) == 1
        assert sum(e.get("outcome") == "NO_ACTION" for e in tx.diagnosis_events(CASE)) == 1


def test_topology_stall_tracks_completed_rounds_after_evidence():
    actor = "scoping"
    response = {"kind": "response", "actor": actor, "outcome": "ACTIONS"}

    def action(name, result, *, owner=actor, outcome="EXECUTED"):
        return {"kind": "action", "actor": owner, "name": name,
                "outcome": outcome, "result": result}

    def read_result(n):
        return action("read_cli", {"observation_id": f"O{n}", "status": "SUCCEEDED",
                                   "physical_reads": 1})

    def evidence(n):
        return action("record_evidence", {"status": "RECORDED", "evidence_refs": [f"E{n}"]})

    journal = []
    for n in range(1, 5):
        journal.extend([response, read_result(n)])
    notice = {}
    assert scoping_handoff(journal, actor=actor, notice=notice) is None and not notice
    journal.extend([response, evidence(1)])
    for n in range(5, 11):
        journal.extend([response, read_result(n), evidence(n)])
        if n == 6:
            journal.append(action("record_topology", {"operations": [{"ok": True, "changed": False}]}))
        if n == 7:
            journal.append(action("record_topology", {"operations": [{"ok": False, "changed": True}]}))
        if n == 8:
            journal.extend([{**response, "actor": "other"}, action(
                "record_topology", {"operations": [{"ok": True, "changed": True}]}, owner="other")])
        notice = {}
        assert scoping_handoff(journal, actor=actor, notice=notice) is None
        if n in (7, 10):
            assert notice["reason_code"] == "SCOPING_TOPOLOGY_STALLED"
            assert notice["topology_idle_rounds"] == n - 4
        else:
            assert not notice
    journal.append(action("correct_topology", {"operations": [{"ok": True, "changed": True}]}))
    for n in range(11, 15):
        journal.extend([response, read_result(n)])
        notice = {}
        assert scoping_handoff(journal, actor=actor, notice=notice) is None and not notice
    journal.extend([response, evidence(20)])
    for n in range(15, 18):
        journal.extend([response, read_result(n)])
    notice = {}
    assert scoping_handoff(journal, actor=actor, notice=notice) is None
    assert notice["reason_code"] == "SCOPING_TOPOLOGY_STALLED"
    assert notice["topology_idle_rounds"] == 3
    empty = {**response, "outcome": "NO_ACTION"}
    notice = {}
    assert scoping_handoff([*journal, empty], actor=actor, notice=notice) is None
    assert notice["reason_code"] == "NO_ACTION"
    assert scoping_handoff([*journal, empty, empty, empty], actor=actor) == ("NO_ACTION", 1)


async def test_topology_stall_feedback_keeps_scoping_menu(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "topology-stall.db")
    menus, turns = [], []

    def respond(ctx):
        if ctx["capability"] == GDA:
            if not any(t["capability"] == GDA for t in turns):
                assert ctx["events"][0]["message"]["references"] == ["EXAMPLE"]
            turns.append(ctx)
            return [WAIT]
        turns.append(ctx)
        n = len(turns)
        assert "handoff" not in ctx
        assert {"read_cli", "record_evidence", "record_topology"} <= menus[-1]
        notice = ctx.get("stall_feedback", {})
        if n <= 5:
            assert notice.get("reason_code") != "SCOPING_TOPOLOGY_STALLED"
        if n == 1:
            return [read("ip addr")]
        if n == 2:
            return [("record_evidence", {"observation_id": "O1", "line_ranges": [[1, 1]]})]
        if n == 3:
            return [read("ip route")]
        if n == 4:
            return [read("ip addr", device="SECOND")]
        if n == 5:
            return [read("ip route", device="SECOND")]
        if n == 6:
            assert notice["reason_code"] == "SCOPING_TOPOLOGY_STALLED"
            assert notice["topology_idle_rounds"] == 3
            assert not ctx["projection"]["topology"]["nodes"]
            return [("record_topology", {"sources": ["E1"], "basis": "observed",
                                         "nodes": [{"id": "EXAMPLE", "type": "device"}]})]
        assert n == 7 and notice.get("reason_code") != "SCOPING_TOPOLOGY_STALLED"
        assert ctx["projection"]["topology"]["nodes"]
        return [("handoff", {"receiver": GDA, "references": ["EXAMPLE"]})]

    captures = {"EXAMPLE": {"ip addr": ADDRESS, "ip route": "default via 192.0.2.1 dev eth0"},
                "SECOND": {"ip addr": ADDRESS, "ip route": "default via 192.0.2.2 dev eth0"}}
    _, _, reads = await run_captures(store, monkeypatch, respond, captures, root=SCOPE, menus=menus)
    assert len(reads) == 4
    with store.transaction(write=False) as tx:
        assert tx.handoff_count(CASE) == 1
