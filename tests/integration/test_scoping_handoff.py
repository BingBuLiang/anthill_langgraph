"""Offline production-loop checks for Scoping handoff and collaboration."""

import json
import sqlite3
from collections import Counter
from pathlib import Path

import pytest
from test_ca_a_structural_discovery import ADDRESS, read, run_captures
from test_p30_nested_resource_budget import READ, SCOPE, ReadEnvironment
from test_runtime_evaluation import (
    CASE,
    GDA,
    HVA,
    WAIT,
    diagnose,
    visible_text_from_wire,
)
from test_runtime_p2a import ABSTAIN, finish

from anthill.case.records import CaseStatus
from anthill.host.history import material_delivered, new_observation, scoping_handoff
from anthill.host.resources import BudgetResource as Budget
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

PARTIAL = ("handoff", {"receiver": GDA, "content": "The remote path remains unresolved."})
INVALID = ("handoff", {"receiver": GDA})
SKILL = ("load_skill", {"skill_id": "diagnostic.ospf"})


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
    offers = [scoping_handoff(journal[:i]) for i, e in enumerate(journal)
              if e["kind"] == "invoked"]
    assert offers[:14] == [None] * 14
    assert offers[14] == ("SCOPING_STALLED", 1)


@pytest.mark.parametrize(("trigger", "cite_observation"), [
    ("SCOPING_STALLED", False), ("NO_ACTION", False), ("SCOPING_STALLED", True),
])
async def test_initial_handoff_through_independent_review_and_finish(
    tmp_path, monkeypatch, trigger, cite_observation,
):
    store = SQLiteDomainStore(tmp_path / "case.db")
    counts, submitted, menus = Counter(), [], []
    source = {}
    note = "Only the local interface is known. The remote path is unresolved."
    capture = "2: eth0: <NO-CARRIER> state DOWN\n"
    target = None

    def wire_reply(ctx, payload):
        if trigger == "NO_ACTION" and len(submitted) == 2:
            payload["choices"][0].update(
                finish_reason="stop",
                message={"role": "assistant", "content": "The remote path remains unknown."},
            )

    def respond(ctx):
        nonlocal target
        role = ctx["capability"]
        counts[role] += 1
        n = counts[role]
        items = ctx["workbench"]["feedback"]
        if role == SCOPE:
            if n == 1:
                return [read("ip addr"), SKILL]
            if n == 2:
                source.update(items[0]["result"])
                assert items[1]["result"]["status"] == "LOADED"
            if "handoff" not in ctx:
                assert n <= 4 and "read_cli" in menus[-1]
                return [read("ip addr"), SKILL]
            assert menus[-1] == {"handoff"} and ctx["handoff"]["reason_code"] == trigger
            if trigger == "NO_ACTION":
                assert n == 3
                assert any(m.get("content") == "The remote path remains unknown."
                           and "tool_calls" not in m for m in submitted[-1]["messages"])
            else:
                assert n == 5 and items[0]["result"]["raw_delivery"] == "ALREADY_VISIBLE"
                assert items[1]["result"]["status"] == "ALREADY_VISIBLE"
            citation = source["observation_id"] if cite_observation else source["material_ref"]
            return [("handoff", {"receiver": GDA, "content": note,
                                 "references": [citation]})]
        if n == 1:
            [event] = ctx["events"]
            msg = event["message"]
            if role == GDA:
                assert msg["primitive"] == "HANDOFF" and msg["content"] == note
                assert event["source_only_refs"] == [source["material_ref"]]
                assert capture not in str(ctx)
            else:
                assert role == HVA and msg["primitive"] == "REQUEST"
                assert msg["targets"] == [target]
            [obs] = ctx["workbench"]["observation_summary"]
            assert obs["observation_id"] == source["observation_id"]
            return [("read_observation", {"observation": obs["observation_id"]})]
        if n == 2:
            pin = items[0]["result"]["material_ref"]
            assert visible_text_from_wire(ctx, submitted[-1], pin) == capture
            if role == HVA:
                return [("report", {"reviews": [{
                    "verdict": "SUPPORTED", "coverage": "FULL_MECHANISM",
                    "reason": "The only interface on this path reports DOWN.",
                    "references": [pin],
                }]}), WAIT]
            return [("record_hypotheses", {"hypotheses": [{
                "mechanism": "Local interface down prevents egress.",
                "rationale": "The recorded link state is DOWN.",
                "fault_targets": ["EXAMPLE"], "sources": [pin],
            }]})]
        assert role == GDA
        if n == 3:
            [target] = items[0]["result"]["hypotheses"]
            return [("request", {"targets": [target], "content": "Check the link state."}), WAIT]
        if n == 4:
            review = ctx["events"][0]["message"]
            assert review["primitive"] == "REPORT" and review["sender"] == HVA
            refs = [source["material_ref"]]
            return [("save_diagnosis", {
                "kind": "CONCLUDE", "summary": "The local interface is down.",
                "hypothesis": target, "reports": [review["message_id"]], "sources": refs,
                "locations": [{"device": "EXAMPLE", "object": "eth0",
                               "fault_kind": "OPERATIONAL", "sources": refs}],
                "explains": [{"symptom": "symptom-1",
                                        "reason": "The down interface prevents egress."}],
            })]
        assert n == 5 and items[0]["outcome"] == "EXECUTED", items
        return [("finish", {"note": "The interface is down.",
                            "results": [items[0]["result"]]})]

    result, wires, reads = await run_captures(
        store, monkeypatch, respond, {"EXAMPLE": {"ip addr": capture}}, root=SCOPE,
        allow_model_raw_output=True, submitted=submitted, menus=menus, wire_reply=wire_reply,
    )
    assert reads == [("EXAMPLE", "ip addr")]
    assert result.status == CaseStatus.COMPLETED and counts[HVA] == 2
    with store.transaction(write=False) as tx:
        assert tx.handoff_count(CASE) == 1 and not tx.relations(CASE)
        assert not tx.topology(CASE).nodes
        assert source["material_ref"] in material_delivered(tx, CASE, GDA)
        assert not any(e["kind"] == "quiescence" for e in tx.diagnosis_events(CASE))
        ledger = tx.budget(CASE)[1]
        assert ledger.used[Budget.LLM_CALL] == len(wires)
        assert ledger.used[Budget.LLM_REGULAR_CALL] == len(wires) - 1
        assert ledger.used[Budget.LLM_TOKEN] == len(wires) * 25


@pytest.mark.parametrize("regular", [0, 1, 2])
async def test_last_regular_call_and_two_corrections(tmp_path, monkeypatch, regular):
    store = SQLiteDomainStore(tmp_path / "limited.db")
    env, menus = ReadEnvironment(), []

    def respond(ctx):
        if ctx["capability"] == GDA:
            assert ctx["events"][0]["message"]["content"] == PARTIAL[1]["content"]
            return [ABSTAIN]
        if "handoff" not in ctx:
            assert len(menus) <= regular and "read_network_state" in menus[-1]
            return [READ]
        offer = ctx["handoff"]
        assert menus[-1] == {"handoff"} and offer["reason_code"] == "REGULAR_CALLS_EXHAUSTED"
        assert offer["remaining_corrections"] == 3 - offer["attempt"]
        if offer["attempt"] == 1:
            return [INVALID]
        [previous] = ctx["workbench"]["feedback"]
        assert previous["outcome"] == "REJECTED"
        if offer["attempt"] == 2:
            assert previous["detail"][0]["field_path"] == "content"
            return [READ]
        assert previous["reason_code"] == "HANDOFF_REQUIRED"
        return [PARTIAL]

    result, wires = await diagnose(
        store, monkeypatch, respond, root=SCOPE, environment=env, menus=menus,
        quotas={Budget.LLM_CALL: 8, Budget.LLM_REGULAR_CALL: regular, Budget.NETWORK_READ: 2},
    )
    assert len(wires) == 3 + regular and len(env.backend.calls) == regular
    assert result.termination["reason_code"] == "BUDGET_EXHAUSTED"
    with store.transaction(write=False) as tx:
        ledger = tx.budget(CASE)[1]
        assert tx.handoff_count(CASE) == 1 and not ledger.reservations
        assert ledger.used.get(Budget.LLM_REGULAR_CALL, 0) == regular
        assert ledger.used[Budget.LLM_CALL] == regular + 3
        assert ledger.used[Budget.LLM_TOKEN] == 25 * (regular + 3)


@pytest.mark.parametrize("mixed", [False, True])
async def test_voluntary_handoff_corrections_and_mixed_accounting(tmp_path, monkeypatch, mixed):
    store = SQLiteDomainStore(tmp_path / "voluntary.db")
    menus, env = [], ReadEnvironment()

    def respond(ctx):
        if len(menus) == 1:
            return [READ, INVALID, WAIT] if mixed else [WAIT, INVALID]
        if ctx["capability"] == SCOPE:
            assert ctx["handoff"]["attempt"] == len(menus) and menus[-1] == {"handoff"}
            return [INVALID if len(menus) == 2 else PARTIAL]
        items = ctx["workbench"]["feedback"]
        return [finish(items)] if items else [ABSTAIN]

    result, wires = await diagnose(
        store, monkeypatch, respond, root=SCOPE, menus=menus, environment=env,
    )
    assert result.status == CaseStatus.ABSTAINED and len(wires) == 5
    assert len(env.backend.calls) == int(mixed)
    with store.transaction(write=False) as tx:
        ledger = tx.budget(CASE)[1]
        assert ledger.used[Budget.LLM_REGULAR_CALL] == 2 + int(mixed)
        assert ledger.used[Budget.LLM_CALL] == 5 and ledger.used[Budget.LLM_TOKEN] == 125
        assert not ledger.reservations and tx.handoff_count(CASE) == 1


async def test_progress_resets_only_on_changed_structure_or_usable_read(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "progress.db")
    menus = []
    error = "Error: Unrecognized command found at '^' position.\n"
    apply = ("record_topology", {
        "nodes": [{"id": "EXAMPLE", "type": "device"}], "basis": "unresolved",
        "sources": ["task:question"], "note": "Local reachability is unknown.",
    })

    def respond(ctx):
        turn = len(menus)
        if ctx["capability"] == GDA:
            return [WAIT]
        if turn <= 6:
            assert {"record_topology", "correct_topology"} <= menus[-1]
        if turn in (1, 2, 3):
            return [read("ip addr")]
        if turn == 4:
            return [apply]
        if turn in (5, 6):
            return [apply, read("ip addr")]
        if turn == 7:
            return [read("ip route")]
        assert turn == 8 and menus[-1] == {"handoff"}
        assert ctx["handoff"]["reason_code"] == "SCOPING_STALLED"
        failed = next(obs for obs in ctx["workbench"]["observation_summary"]
                      if obs["command"] == "ip route")
        assert failed["status"] == "SUCCEEDED" and failed["cli_status"] == "COMMAND_ERROR"
        return [PARTIAL]

    _, _, reads = await run_captures(
        store, monkeypatch, respond, {"EXAMPLE": {"ip addr": ADDRESS, "ip route": error}},
        root=SCOPE, menus=menus, allow_model_raw_output=True,
    )
    assert reads == [("EXAMPLE", "ip addr"), ("EXAMPLE", "ip route")]


async def test_case_cap_leaves_unused_corrections_for_gda(tmp_path, monkeypatch):
    env, menus = ReadEnvironment(), []
    store = SQLiteDomainStore(tmp_path / "reserve.db")

    def respond(ctx):
        if len(menus) == 1:
            assert "read_network_state" in menus[-1]
            return [READ]
        if ctx["capability"] == SCOPE:
            assert ctx["handoff"]["reason_code"] == "CASE_CALL_RESERVE"
            assert menus[-1] == {"handoff"}
            return [PARTIAL]
        feedback = ctx["workbench"]["feedback"]
        return [finish(feedback)] if feedback else [ABSTAIN]

    result, wires = await diagnose(
        store, monkeypatch, respond, root=SCOPE, menus=menus, environment=env,
        quotas={Budget.LLM_CALL: 4, Budget.NETWORK_READ: 1},
    )
    assert result.status == CaseStatus.ABSTAINED and len(env.backend.calls) == 1
    assert [w["capability"] for w in wires] == [SCOPE, SCOPE, GDA, GDA]
    with store.transaction(write=False) as tx:
        ledger = tx.budget(CASE)[1]
        assert ledger.used[Budget.LLM_REGULAR_CALL] == 3
        assert ledger.used[Budget.LLM_CALL] == 4 and ledger.used[Budget.LLM_TOKEN] == 100


async def test_repeated_search_and_changed_purpose_do_not_reset_stall(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "search.db")
    menus = []
    lookup = None

    def respond(ctx):
        nonlocal lookup
        n = len(menus)
        if ctx["capability"] == GDA:
            return [WAIT]
        if n == 1:
            return [read("ip addr")]
        if n == 2:
            oid = ctx["workbench"]["feedback"][0]["result"]["observation_id"]
            lookup = "search_observations", {"observations": [oid], "query": "eth0"}
            return [lookup]
        if n == 3:
            assert ctx["workbench"]["feedback"][0]["result"]["status"] == "OK"
            return [lookup]
        if n == 4:
            assert ctx["workbench"]["feedback"][0]["result"]["status"] == "REUSED_QUERY"
            name, args = read("ip addr")
            return [(name, {**args, "purpose": "Check the same interface again."})]
        assert n == 5 and menus[-1] == {"handoff"}
        cached = ctx["workbench"]["feedback"][0]["result"]
        assert cached["reused"] and cached["physical_reads"] == 0
        assert ctx["handoff"]["reason_code"] == "SCOPING_STALLED"
        return [PARTIAL]

    _, _, reads = await run_captures(
        store, monkeypatch, respond, {"EXAMPLE": {"ip addr": ADDRESS}},
        root=SCOPE, menus=menus, allow_model_raw_output=True,
    )
    assert reads == [("EXAMPLE", "ip addr")]


async def test_identical_dynamic_refresh_does_not_reset_stall(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "identical.db")
    env, menus = ReadEnvironment(), []

    def respond(ctx):
        if ctx["capability"] == GDA:
            return [WAIT]
        if len(menus) <= 4:
            assert "read_network_state" in menus[-1]
            return [READ]  # The dynamic adapter permits explicit refresh.
        assert len(menus) == 5 and menus[-1] == {"handoff"}
        assert ctx["handoff"]["reason_code"] == "SCOPING_STALLED"
        return [PARTIAL]

    await diagnose(store, monkeypatch, respond, root=SCOPE, environment=env, menus=menus)
    assert len(env.backend.calls) == 4
    with store.transaction(write=False) as tx:
        assert len(tx.observations(CASE)) == 4


@pytest.mark.parametrize("limit", [3, 5])
async def test_explicit_regular_limit_finishes_first_and_hard_cap_still_wins(
    tmp_path, monkeypatch, limit,
):
    store = SQLiteDomainStore(tmp_path / "hard.db")
    env, menus = ReadEnvironment(), []

    def respond(ctx):
        if len(menus) <= 3:
            assert "read_network_state" in menus[-1]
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
