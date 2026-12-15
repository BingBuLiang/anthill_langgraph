"""No forced tool menus; scarce and provably unsent invocations conserve authorization."""

from collections import Counter

import pytest
from test_runtime_evaluation import CASE, GDA, HVA, WAIT, diagnose
from test_runtime_p2a import ABSTAIN

from anthill.host.resources import BudgetResource
from anthill.case.records import CaseStatus
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

REQUEST = ("request", {"receiver": HVA, "content": "Check available records."})


@pytest.mark.parametrize("child_calls", [0, 2])
async def test_shared_case_budget_does_not_reserve_parent_terminal_call(tmp_path, monkeypatch, child_calls):
    store = SQLiteDomainStore(tmp_path / "balance.db")
    counts = Counter()

    def respond(ctx):
        role = ctx["capability"]
        counts[role] += 1
        if role == HVA:
            return [("inspect_evidence", {"ref": "ev:unknown"})]
        assert counts[GDA] == 1
        return [ABSTAIN, REQUEST, WAIT]

    result, wires = await diagnose(
        store,
        monkeypatch,
        respond,
        quotas={BudgetResource.LLM_CALL: 1 + child_calls},
    )
    assert result.status == CaseStatus.STOPPED
    assert result.termination["reason_code"] == "BUDGET_EXHAUSTED"
    assert len(wires) == 1 + child_calls
    assert counts[GDA] == 1 and counts[HVA] == child_calls
    with store.transaction(write=False) as tx:
        ledger = tx.budget(CASE)[1]
        assert ledger.used[BudgetResource.LLM_CALL] == 1 + child_calls
        assert not ledger.reservations and not tx.relations(CASE)
        assert not any(e.get("name") == "report" for e in tx.diagnosis_events(CASE))
