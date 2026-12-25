"""Offline operator exports preserve the stored pool and the SQLite file."""

import json

import pytest

from anthill.case.records import CaseRecord, DiagnosisGoal, TaskContract
from anthill.contracts.errors import ContractViolation
from anthill.infrastructure.agent_trajectory import export_agent_trajectory
from anthill.infrastructure.diagnosis_graph_export import export_graphs
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.infrastructure.topology_export import export_topology
from anthill.topology.pool import AddEdge, RetractEdge, ReviseEdge, UpsertNode

CASE = "case:topology"


@pytest.fixture
def store(tmp_path):
    store = SQLiteDomainStore(tmp_path / "state.sqlite3")
    task = TaskContract(question="why?", goal=DiagnosisGoal.single_symptom("why?"),
                        readable_devices=frozenset({"A"}))
    with store.transaction() as tx:
        tx.create(CaseRecord(case_id=CASE, task=task))
    return store


def test_preserves_full_pool_and_isolated_objects(store, tmp_path):
    with store.transaction() as tx:
        before = tx.topology(CASE)
        pool = before.model_copy(deep=True)
        common = dict(sources=["obs:fixture"], basis="observed")
        for key in ("A", "B", "C"):
            pool.apply(UpsertNode(id=key, type="service", **common))
        pool.apply(AddEdge(source="A", relation="depends", target="B", **common))
        tx.replace_topology(before, pool)
    path = export_topology(store.path, CASE, tmp_path)
    assert path.name == "topology_pool.json"
    assert json.loads(path.read_text()) == pool.model_dump(mode="json")
    with store.transaction(write=False) as tx:
        assert tx.topology(CASE) == pool
    assert not list(tmp_path.glob("*.svg"))


def test_edge_property_persistence_and_transaction_rollback(store):
    first = {"sources": ["E1"], "basis": "observed"}
    second = {"sources": ["E2"], "basis": "inferred"}
    with store.transaction() as tx:
        before = tx.topology(CASE)
        pool = before.model_copy(deep=True)
        for key in ("A", "B"):
            pool.apply(UpsertNode(id=key, type="device", **first))
        pool.apply(AddEdge(source="A", relation="links", target="B",
                           properties={"ip": "192.0.2.1", "state": "up"}, **first))
        pool.apply(ReviseEdge(edge_id="e1", property="ip", value="192.0.2.2", **second))
        tx.replace_topology(before, pool)
    with store.transaction(write=False) as tx:
        restored = tx.topology(CASE)
        assert restored == pool
        assert restored.edges["e1"].supports[0].sources == ["E1"]
        assert restored.edges["e1"].properties["ip"].supports[0].sources == ["E2"]
        assert restored.edges["e1"].properties["state"].supports[0].sources == ["E1"]
    with pytest.raises(RuntimeError, match="rollback"):
        with store.transaction() as tx:
            before = tx.topology(CASE)
            updated = before.model_copy(deep=True)
            updated.apply(RetractEdge(retract_edge="e1", property="ip", reason="incorrect"))
            tx.replace_topology(before, updated)
            raise RuntimeError("rollback")
    with store.transaction(write=False) as tx:
        assert tx.topology(CASE) == pool


def test_empty_pool_and_missing_terminal(store, tmp_path):
    path = export_topology(store.path, CASE, tmp_path)
    assert json.loads(path.read_text())["nodes"] == {}
    assert "TERMINAL_CHECKPOINT_NOT_FOUND" in export_graphs(store.path, CASE, tmp_path)["cognition"]
    with store.transaction(write=False) as tx:
        assert tx.get(CASE).revision == 0


@pytest.mark.parametrize("name", ["cognition_graph", "topology_pool", "multi_agent_trace"])
def test_no_export_can_replace_state_db(tmp_path, name):
    db = tmp_path / (name + ".json")
    store = SQLiteDomainStore(db)
    with store.transaction() as tx:
        task = TaskContract(question="why?", goal=DiagnosisGoal.single_symptom("why?"),
                            readable_devices=frozenset({"A"}))
        tx.create(CaseRecord(case_id=CASE, task=task))
    with pytest.raises(ContractViolation, match="EXPORT_TARGET_IS_STATE_DB"):
        if name == "multi_agent_trace":
            export_agent_trajectory(tmp_path, CASE, (), db_path=db)
        elif name == "topology_pool":
            export_topology(db, CASE, tmp_path)
        else:
            export_graphs(db, CASE, tmp_path)
    with store.transaction(write=False) as tx:
        assert tx.get(CASE).case_id == CASE


def test_unbound_finish_cannot_overwrite_prior_export(store, tmp_path):
    path = tmp_path / "cognition_graph.json"
    previous = '{"case_id":"prior"}'
    path.write_text(previous)
    with store.transaction() as tx:
        tx.record(CASE, kind="finished", outcome="COMPLETED")
    errors = export_graphs(store.path, CASE, tmp_path)
    assert "DIAGNOSIS_RESPONSE_AUDIT_MISMATCH" in errors["cognition"]
    assert path.read_text() == previous
    with store.transaction(write=False) as tx:
        assert tx.get(CASE).revision == 0
