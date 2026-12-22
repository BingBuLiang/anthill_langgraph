"""Startup Scoping consumes the Case meter without a private quota."""

from test_runtime_evaluation import CASE, diagnose

from anthill.host.budget import BudgetResource
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

SCOPING = "diagnosis.scoping"


async def test_startup_scoping_uses_shared_case_ceiling(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "scoping.db")
    turns = []

    def respond(ctx):
        assert ctx["capability"] == SCOPING
        turns.append(ctx["instance_handle"])
        return [("query_topology", {"purpose": "Check links."})]

    _, wires = await diagnose(store, monkeypatch, respond, root=SCOPING,
                              quotas={BudgetResource.LLM_CALL: 10})
    assert len(turns) == len(wires) == 8
    assert [wire["stall_feedback"]["remaining_corrections"] for wire in wires[3:5]] == [2, 1]
    assert [wire["handoff"]["attempt"] for wire in wires[5:]] == [1, 2, 3]
    with store.transaction(write=False) as tx:
        owner = tx.execution(CASE)[0]
        row = tx.instances(CASE)[owner]
        assert row["status"] == "DONE"
        assert len(set(turns)) == 1
        budget = tx.budget(CASE)[1]
        assert budget.used[BudgetResource.LLM_CALL] == len(turns)
        assert budget.available(BudgetResource.LLM_CALL) == 2
        assert budget.used[BudgetResource.LLM_REGULAR_CALL] == 5
        events = tx.diagnosis_events(CASE)
        assert events[-1]["reason_code"] == "HANDOFF_ATTEMPTS_EXHAUSTED"
        assert sum(e.get("reason_code") == "HANDOFF_REQUIRED" for e in events) == 3
        assert not budget.reservations
        assert budget.used.get(BudgetResource.NETWORK_READ, 0) == 0
