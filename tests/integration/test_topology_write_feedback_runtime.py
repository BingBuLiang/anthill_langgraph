"""Topology writes use public feedback and private facts in the real runtime."""

from test_ca_a_structural_discovery import read, run_captures
from test_runtime_evaluation import CASE, WAIT
from test_runtime_p2a import ABSTAIN
from test_structural_assertions_k4 import SCOPING, structural_case

from anthill.context.feedback import topology_discovery_feedback
from anthill.host.legacy_contract import recovery_progress, scoping_progress
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.topology import tools as topology_tools


async def test_staged_features_retry_changed_nodes_after_partial_write(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "staged.db")
    command = "display current-configuration"
    attempts = []

    def fail_initial_merge(tx, graph, device):
        attempts.append(device)
        raise RuntimeError("initial merge unavailable")

    monkeypatch.setattr(topology_tools, "merge_features", fail_initial_merge)
    record = {"sources": ["task:question"], "basis": "unresolved", "note": "Check links."}
    steps = iter([
        [read(command)],
        [("record_topology", {**record, "nodes": [{"id": "R1", "type": "router"}]})],
        [("record_topology", {
            **record, "nodes": [{"id": "EXAMPLE", "type": "router"}],
            "relations": [{"source": "EXAMPLE", "relation": "connected_to", "target": "missing"}],
        })],
        [WAIT],
        [("handoff", {"receiver": "GDA", "references": []})],
        [ABSTAIN],
        [("finish_diagnosis", {"results": ["R1"]})],
    ])
    result, _, reads = await run_captures(
        store, monkeypatch, lambda _: next(steps), {"EXAMPLE": {command: "ospf 1\nreturn\n"}},
        root=SCOPING,
    )
    assert reads == [("EXAMPLE", command)]
    assert attempts == ["EXAMPLE"]
    assert result.status == "ABSTAINED"
    with store.transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
        writes = [e for e in events if e.get("name") == "record_topology"]
        assert [e["feedback"]["status"] for e in writes] == ["UPDATED", "PARTIAL"]
        assert [e["features"] for e in events if e["kind"] == "pending_features"] == [
            {"OSPF": ["O1", None]}, {},
        ]
        features = tx.topology(CASE).nodes["EXAMPLE"].properties["observed_features"]
        assert [item.value for item in features] == ["OSPF"]
        assert all(not row["turn"] for row in tx.instances(CASE).values())


async def test_topology_feedback_runtime(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "topology-feedback.db")
    turns = 0

    def respond(ctx):
        nonlocal turns
        turns += 1
        if turns == 1:
            return [("record_topology", {
                "sources": ["task:question"], "basis": "unresolved", "note": "unknown",
                "nodes": [{"id": "R1", "type": "router"}],
                "relations": [{"source": "R1", "relation": "connected_to", "target": "missing"}],
            })]
        if turns == 2:
            return [("correct_topology", {"corrections": [
                {"action": "retract", "node_id": "R1", "reason": "incorrect"},
            ]})]
        return [WAIT]

    await structural_case(store, monkeypatch, respond)
    with store.transaction(write=False) as tx:
        events = [e for e in tx.diagnosis_events(CASE) if e.get("name") in {
            "record_topology", "correct_topology"}]
    assert len(events) == 2
    record, correction = events
    assert record["feedback"]["status"] == "PARTIAL"
    assert record["feedback"]["nodes"] == ["R1"]
    assert record["feedback"]["relations"] == []
    assert set(record["feedback"]["errors"][0]) == {"path", "message"}
    assert record["runtime_facts"]["topology_changed"] is True
    assert record["runtime_facts"]["topology_transition"]
    assert correction["feedback"]["status"] == "UPDATED"
    assert correction["feedback"]["nodes"] == ["R1"]
    assert correction["runtime_facts"]["topology_changed"] is True
    for action in (record, correction):
        assert recovery_progress(action)
        assert scoping_progress(action, by_id={}, seen=set(), archive_intervals={})
    unchanged = {**record, "runtime_facts": {"topology_changed": False}}
    assert not recovery_progress(unchanged)
    assert not scoping_progress(unchanged, by_id={}, seen=set(), archive_intervals={})

    def reads(count):
        return [{"kind": "action", "actor": "a", "outcome": "EXECUTED", "name": "read_cli",
                 "result": {"status": "SUCCEEDED", "observation_id": str(i), "physical_reads": 1}}
                for i in range(count)]

    changed = {**record, "actor": "a", "kind": "action"}
    assert topology_discovery_feedback([*reads(3), {**changed, "runtime_facts": {"topology_changed": False}}], "a")
    assert topology_discovery_feedback([*reads(3), changed], "a") is None
