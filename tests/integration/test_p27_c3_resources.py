"""Explicit Case call limits are durable, independent of old role lease fractions."""

from collections import Counter

import pytest
from test_p30_nested_resource_budget import delegate
from test_runtime_evaluation import CASE, GDA, HVA, WAIT, diagnose

from anthill.host.resources import BudgetResource as Budget
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


@pytest.mark.parametrize("limit", [None, 8, 0])
async def test_runtime_call_count_uses_only_physical_sdk_invocations(tmp_path, monkeypatch, limit):
    store = SQLiteDomainStore(tmp_path / "state.db")
    turns = Counter()

    def respond(ctx):
        capability = ctx["capability"]
        turns[capability] += 1
        if capability == GDA:
            return [delegate(HVA), WAIT] if turns[capability] == 1 else [WAIT]
        if turns[capability] < 10:
            return [("inform", {"receiver": GDA, "content": "Review not yet complete."})]
        assert turns[capability] == 10
        return [("report", {"request_id": ctx["inbound"][0], "content": "Records reviewed."}), WAIT]

    result, wires = await diagnose(
        store, monkeypatch, respond, quotas={Budget.NETWORK_READ: 0, Budget.LLM_CALL: limit},
    )
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        ledger = tx.budget(CASE, "execution")[1]
        assert ledger.limits[Budget.LLM_CALL] == limit
        assert ledger.used.get(Budget.LLM_CALL, 0) == len(wires)
        assert not ledger.reservations
        assert not tx.observations(CASE)
        assert ledger.used.get(Budget.NETWORK_READ, 0) == 0
        assert not tx.relations(CASE)
    if limit is None:
        assert turns[HVA] == 10 and result.termination["reason_code"] == "GLOBAL_QUIESCENCE"
    else:
        assert len(wires) == limit and result.termination["reason_code"] == "BUDGET_EXHAUSTED"
