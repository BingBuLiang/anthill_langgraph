import pytest

from anthill.host.budget import BudgetResource
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from test_runtime_evaluation import CASE, WAIT, RECORD_SAMPLE, append_observation, diagnose
from test_structural_assertions_k4 import SCOPING, structural_case


async def test_feedback_failure_does_not_commit_topology(tmp_path, monkeypatch):
    import anthill.topology.tools as tools

    store = SQLiteDomainStore(tmp_path / "atomicity.db")
    calls = 0

    def fail_after_write(_result):
        raise RuntimeError("injected feedback processing failure")

    monkeypatch.setattr(tools, "structure_changed", fail_after_write)

    def respond(_ctx):
        nonlocal calls
        calls += 1
        if calls == 1:
            return [("record_topology", {
                "sources": ["task:question"], "basis": "unresolved", "note": "unknown",
                "nodes": [{"id": "R1", "type": "router"}],
            })]
        return [WAIT]

    await structural_case(store, monkeypatch, respond)
    with store.transaction(write=False) as tx:
        events = [e for e in tx.diagnosis_events(CASE) if e.get("name") == "record_topology"]
        assert events[0]["outcome"] == "FAILED"
        assert "R1" not in tx.topology(CASE).nodes


@pytest.mark.parametrize("correct", [False, True])
@pytest.mark.parametrize("failure_stage", ["facts", "wire"])
async def test_scan_charge_survives_feedback_failure(tmp_path, monkeypatch, correct, failure_stage):
    import anthill.topology.tools as tools

    store = SQLiteDomainStore(tmp_path / "scan-atomicity.db")
    wires, charges = [], []

    def fail(*_args):
        raise RuntimeError("injected feedback failure")

    def respond(_ctx):
        if len(wires) == 1:
            append_observation(store)
            return [RECORD_SAMPLE, ("record_topology", {
                "sources": ["task:question"], "basis": "unresolved", "note": "unknown",
                "nodes": [{"id": "R1", "type": "router", "properties": {"x": 0}}],
            })]
        if len(wires) == 2:
            with store.transaction(write=False) as tx:
                charges.append(tx.budget(CASE)[1].used[BudgetResource.ARCHIVE_SCAN_BYTES])
            if failure_stage == "facts":
                monkeypatch.setattr(tools, "structure_changed", fail)
            else:
                monkeypatch.setattr(tools.TopologyWriteFeedback, "wire", fail)
            if correct:
                return [("correct_topology", {"corrections": [{
                    "action": "replace_property", "node_id": "R1", "property": "x",
                    "value": 1, "sources": ["E1"], "basis": "observed",
                }]})]
            return [("record_topology", {"sources": ["E1"], "basis": "observed",
                                         "nodes": [{"id": "R2", "type": "router"}]})]
        return [WAIT]

    await diagnose(store, monkeypatch, respond, root=SCOPING, submitted=wires)
    with store.transaction(write=False) as tx:
        name = "correct_topology" if correct else "record_topology"
        events = [e for e in tx.diagnosis_events(CASE) if e.get("name") == name]
        assert events[-1]["outcome"] == "FAILED"
        nodes = tx.topology(CASE).nodes
        assert "R2" not in nodes
        assert nodes["R1"].properties["x"][0].value == 0
        ledger = tx.budget(CASE)[1]
        assert ledger.used[BudgetResource.ARCHIVE_SCAN_BYTES] == charges[0] + len(b"sample state closed")
        assert not ledger.reservations
