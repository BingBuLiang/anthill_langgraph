"""Topology assertion guards checked at the real SDK response and SQLite commit."""

from json import loads
from types import SimpleNamespace

import pytest
from test_ca_a_structural_discovery import query, read, run_captures
from test_runtime_evaluation import CASE, WAIT
from test_structural_assertions_k4 import (
    SCOPING,
    graph,
    interface,
    record_nodes,
    records,
    structural_case,
)

from anthill.case.records import CaseStatus
from anthill.context.decision_history import Delivery, History, Receipt, Task, Turn
from anthill.context.history import _expired_empty_topology
from anthill.infrastructure.storage.sqlite_store import DomainTransaction, SQLiteDomainStore
from anthill.topology.versions import topology_version


@pytest.mark.parametrize("invalid", [
    {"world": {"new_nodes": []}},
    {"operations": [{"id": "EXAMPLE", "type": "device", "basis": "observed", "sources": ["span:none"]}]},
    {"assertions": [{"subject": "EXAMPLE", "basis_refs": ["span:unknown"], "need_create": True}]},
    {"assertions": [{"subject": "EXAMPLE", "basis_refs": ["span:unknown", "span:unknown"]}]},
    {"assertions": [{"subject": "EXAMPLE", "basis_refs": ["obs:guess"]}]},
    {"assertions": [{"subject": "EXAMPLE", "basis_refs": ["ev:obs:guess:raw-cli"]}]},
])
async def test_legacy_untyped_or_undelivered_input_cannot_publish_structure(tmp_path, monkeypatch, invalid):
    store = SQLiteDomainStore(tmp_path / "admission.db")
    sent = False

    def respond(context):
        nonlocal sent
        if sent:
            return [WAIT]
        sent = True
        return [("record_topology", invalid), WAIT]

    await structural_case(store, monkeypatch, respond)
    [record] = records(store, "record_topology")
    assert record["outcome"] == "REJECTED"
    assert not graph(store).nodes and not graph(store).edges


@pytest.mark.parametrize("mode", ["unchanged", "updated", "withdrawn"])
async def test_delivered_empty_topology_query_stays_in_native_pair(tmp_path, monkeypatch, mode):
    change = mode != "unchanged"
    append = DomainTransaction.append_diagnosis_event

    def revoke_after_write(tx, case, seq, event):
        append(tx, case, seq, event)
        if event["kind"] == "action" and event["name"] == "record_topology":
            tx.record(case, kind="runtime_epochs", config_epoch="withdrawn", state_epoch="changed")

    if mode == "withdrawn":
        monkeypatch.setattr(DomainTransaction, "append_diagnosis_event", revoke_after_write)

    store = SQLiteDomainStore(tmp_path / "topology.db")
    wires = []
    rounds = 0

    def respond(context):
        nonlocal rounds
        if context["capability"] != SCOPING:
            return [WAIT]
        rounds += 1
        if rounds == 1:
            return [query(), ("list_commands", {"device": "EXAMPLE"})]
        if rounds == 2:
            return [read("ip addr")]
        if rounds == 3:
            return [("record_evidence", {"observation_id": "O1", "line_ranges": [[1, 1]]})]
        if rounds == 4:
            [entry] = context["projection"]["feedback"]
            pin = entry["result"]["evidence_refs"][0]
            return [record_nodes([pin], interface())] if change else [query()]
        if rounds == 5:
            return [query()]
        if 5 < rounds < 8:
            return [query(node=f"unknown-{rounds}")]
        return [WAIT]

    result, _, _ = await run_captures(
        store, monkeypatch, respond, {"EXAMPLE": {"ip addr": "Local interface eth0 is UP.\n"}},
        root=SCOPING, submitted=wires, pos_wink="off",
    )
    if change:
        assert records(store, "record_topology")[0]["result"]["nodes_changed"] == 1
    if mode == "withdrawn":
        assert rounds == 4
        assert result.status == CaseStatus.STOPPED
        with store.transaction(write=False) as tx:
            assert any(row.get("reason_code") == "POLICY_DENIED"
                       for row in tx.diagnosis_events(CASE))
        return
    assert rounds >= 8
    assert any(row["result"]["nodes"] for row in records(store, "query_topology")) == change

    native = [(m["tool_call_id"], loads(m["content"])) for m in wires[4]["messages"]
              if m["role"] == "tool"]
    query_id, prior = next((i, r) for i, r in native if r.get("name") == "query_topology")
    assert (query_id, prior["outcome"]) == ("call-0", "EXECUTED")
    assert next(r for i, r in native if i == "call-1")["name"] == "list_commands"
    if change:
        assert set(prior["result"]) == {"status", "guidance"}
        assert prior["result"]["status"] == "HISTORICAL_TOPOLOGY_EXPIRED"
        later = [loads(m["content"]) for m in wires[7]["messages"] if m["role"] == "tool"]
        assert not any(r.get("result", {}).get("status") == "HISTORICAL_TOPOLOGY_EXPIRED"
                       for r in later)
        with store.transaction(write=False) as tx:
            log = tx.diagnosis_events(CASE)
        original = records(store, "query_topology")[0]
        assert original["result"]["nodes"] == []
        assert not any(
            origin[:2] == [original["turn"], original["ordinal"]]
            for row in log if row["kind"] == "material_delivered"
            for origin in row.get("origins", ())
        )
    else:
        assert prior["result"] == {"nodes": [], "edges": [], "truncated": False}



@pytest.mark.parametrize("boundary", [
    "same", "missing", "split", "different_task", "different_epoch", "filtered", "missing_version",
    "nonempty", "different_case_rev",
])
def test_expired_topology_requires_an_exact_complete_original_proof(boundary):
    scope = CASE, "scoper"
    task = Task(scope, "current")
    empty = topology_version({"case_id": CASE, "nodes": {}, "edges": {}})
    original = {"nodes": [], "edges": [], "truncated": False,
                "_selection_version": topology_version({})}
    if boundary == "missing_version":
        original.pop("_selection_version")
    elif boundary == "nonempty":
        original["nodes"] = [{"id": "legacy-visible"}]
    event = {"name": "query_topology", "outcome": "EXECUTED", "result": original, "turn": "t0"}
    receipts = (Receipt(0, "c0", 1), Receipt(1, "c1", 2))
    if boundary == "missing":
        proofs = (Delivery(scope, "t0", "input1", receipts[:1]),)
    elif boundary == "split":
        proofs = tuple(Delivery(scope, "t0", f"input{i}", (proof,))
                       for i, proof in enumerate(receipts))
    else:
        proofs = (Delivery(scope, "t0", "input1", receipts),)
    turn = Turn(
        Task(scope, "other") if boundary == "different_task" else task, "t0", 0, {},
        (event, {"name": "list_commands"}), True,
        "old_epoch" if boundary == "different_epoch" else "live", False, proofs,
    )
    tx = SimpleNamespace(
        get=lambda _: SimpleNamespace(revision=1),
        turn_basis=lambda *_: {
            "topology": "prior_nonempty" if boundary == "filtered" else empty,
            "case": 0 if boundary == "different_case_rev" else 1,
        },
    )
    state = {"_topology_execution": "live",
             "_decisions": SimpleNamespace(history=History(task, (turn,)))}
    assert _expired_empty_topology(tx, CASE, event, {"current": {}}, state) == (boundary == "same")
