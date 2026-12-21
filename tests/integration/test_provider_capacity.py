"""Provider rejections on the production Host and SDK transport."""

import httpx
import pytest
from test_ca_a_structural_discovery import query, read, run_captures
from test_q1_context_retention import bodies
from test_runtime_evaluation import CASE, WAIT

from anthill.host.budget import BudgetResource
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

LIMIT = {"code": "context_length_exceeded", "message": "private provider detail"}
MESSAGE = {
    "type": "invalid_request_error",
    "message": "This model's maximum context length is 8192 tokens. "
               "However, you requested 9000 tokens. Please reduce the length of the messages.",
}


@pytest.mark.parametrize("status, error, outcome", [
    (200, None, "retain"),
    (400, LIMIT, "fold"),
    (400, MESSAGE, "fold"),
    (422, {"type": "context_window_exceeded"}, "fold"),
    (400, LIMIT, "twice"),
    (400, LIMIT, "budget"),
    (400, {"message": "Invalid max_tokens parameter"}, "ordinary"),
    (400, {"message": "This model's maximum context length is 8192 tokens."}, "ordinary"),
    (400, {"code": "invalid_request_error", "message": "Missing messages"}, "ordinary"),
    (429, LIMIT, "transient"),
    (503, MESSAGE, "transient"),
])
async def test_capacity_retry(tmp_path, monkeypatch, status, error, outcome):
    store = SQLiteDomainStore(tmp_path / "capacity.db")
    wires = []

    def respond(ctx):
        n = len(wires)
        assert ctx["remaining_budget"]["LLM_CALL"] == (3 if outcome == "budget" else 8) - n + 1
        if n == 1:
            return [read("ip addr")]
        if n == 2:
            return [query()]
        if n == 3:
            assert [r["material_ref"] for r in bodies(wires[-1])] == ["window:O1:0:13"]
            if error:
                return httpx.Response(status, json={"error": error})
        if n == 4 and outcome == "transient":
            assert bodies(wires[-1]) == bodies(wires[-2])
            assert wires[-1]["tools"] == wires[-2]["tools"]
            return [WAIT]
        if n == 4 and error:
            assert not bodies(wires[-1])
            assert "window:O1:0:13" not in ctx["projection"]["material_refs"]
            assert wires[-1]["max_tokens"] == wires[-2]["max_tokens"] == 6000
            assert wires[-1]["tools"] == wires[-2]["tools"]
            if outcome == "twice":
                return httpx.Response(status, json={"error": error})
        return [WAIT]

    result, _, reads = await run_captures(
        store, monkeypatch, respond, {"EXAMPLE": {"ip addr": "local sample\n"}},
        submitted=wires, quotas={BudgetResource.NETWORK_READ: 1,
                                BudgetResource.LLM_CALL: 3 if outcome == "budget" else 8},
    )
    assert len(reads) == 1
    assert result.termination["reason_code"] == {
        "retain": "GLOBAL_QUIESCENCE", "fold": "GLOBAL_QUIESCENCE",
        "twice": "LLM_INPUT_LIMIT", "budget": "BUDGET_EXHAUSTED",
        "ordinary": "PROVIDER_ERROR", "transient": "GLOBAL_QUIESCENCE",
    }[outcome]
    assert len(wires) == {"retain": 4, "fold": 5, "twice": 4, "transient": 5}.get(outcome, 3)
    with store.transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
        assert "private provider detail" not in str(events)
        turns = [e["turn"] for e in events if e["kind"] == "invoked"]
        if outcome == "transient":
            assert any(e["kind"] == "material_delivered" and e["turn"] == turns[2] for e in events)
        elif error:
            assert not any(e["kind"] == "material_delivered" and e["turn"] == turns[2]
                           for e in events)
        retries = [e for e in events if e["kind"] == "retry"]
        assert len(retries) == int(outcome in ("fold", "twice", "transient"))
        ledger = tx.budget(CASE)[1]
        if outcome == "transient":
            assert retries[0]["reason_code"] == "PROVIDER_ERROR"
        if outcome in ("fold", "transient"):
            assert turns[2] in ledger.reservations
            assert retries[0]["reservation"] in ledger.completed
        assert ledger.used[BudgetResource.LLM_CALL] + len(ledger.reservations) == len(wires)



async def test_context_rejection_without_foldable_material_stops(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "no-history.db")
    wires = []
    result, _, _ = await run_captures(
        store, monkeypatch, lambda ctx: httpx.Response(400, json={"error": LIMIT}),
        {"EXAMPLE": {"ip addr": "unused"}}, submitted=wires,
    )
    assert len(wires) == 1
    assert result.termination["reason_code"] == "LLM_INPUT_LIMIT"
