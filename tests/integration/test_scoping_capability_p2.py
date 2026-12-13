"""The packaged startup Scoping role cannot spend protected Case budget."""

from test_runtime_evaluation import CASE, diagnose

from anthill.contracts.enums import BudgetResource
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

SCOPING = "diagnosis.scoping"


async def test_startup_scoping_keeps_resource_ceiling_and_case_reserve(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "scoping.db")
    turns = []

    def respond(ctx):
        assert ctx["capability"] == SCOPING
        turns.append(ctx["instance_handle"])
        return [("query_topology", {"mode": "LIST_DEVICES"})]

    _, wires = await diagnose(store, monkeypatch, respond, root=SCOPING)
    assert len(turns) == len(wires) == 8
    with store.transaction(write=False) as tx:
        owner = tx.execution(CASE)[0]
        row = tx.instances(CASE)[owner]
        assert row["status"] == "DONE"
        assert row["limits"]["llm_calls"] == 8
        assert row["limits"]["reserve_llm_calls"] == 3
        assert row["limits"]["model_raw_bytes"] == 24 * 1024
        budget = tx.budget(CASE, "execution")[1]
        assert budget.used[BudgetResource.LLM_CALL] >= len(turns)
        assert budget.available(BudgetResource.LLM_CALL) >= 3
        assert not budget.reservations
        assert budget.used.get(BudgetResource.NETWORK_READ, 0) == 0
