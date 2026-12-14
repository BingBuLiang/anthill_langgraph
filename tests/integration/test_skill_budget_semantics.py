"""Native skill access is optional and does not debit real network reads."""

import pytest
from test_p2_material_visibility import READ, READ_POLICY, Replay
from test_runtime_evaluation import CASE, WAIT, diagnose, feedback_from_wire

from anthill.host.resources import BudgetResource
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.capabilities import CapabilityRegistry

SKILL = ("load_skill", {"skill_id": "diagnostic.ospf"})


@pytest.mark.parametrize("stage", ("before", "after", "never"))
async def test_optional_skill_and_physical_reads_have_separate_budget(tmp_path, monkeypatch, stage):
    replay = Replay()
    store = SQLiteDomainStore(tmp_path / "skill.db")
    tasks = {"before": (SKILL, READ), "after": (READ, SKILL), "never": (READ,)}[stage]
    submitted = []
    budgets = []

    def respond(ctx):
        with store.transaction(write=False) as tx:
            ledger = tx.budget(CASE)[1]
            budgets.append(
                (
                    ledger.used.get(BudgetResource.NETWORK_READ, 0),
                    ledger.used.get(BudgetResource.LLM_CALL, 0),
                )
            )
        index = len(budgets) - 1
        if index and index <= len(tasks) and tasks[index - 1] is SKILL:
            [loaded] = feedback_from_wire(ctx, submitted[-1])
            assert loaded["result"]["status"] == "LOADED"
            assert loaded["result"]["skill_id"] == "diagnostic.ospf"
        return [tasks[index]] if index < len(tasks) else [WAIT]

    await diagnose(
        store,
        monkeypatch,
        respond,
        submitted=submitted,
        environment=replay.environment(),
        host_policy=READ_POLICY,
        capabilities=CapabilityRegistry(()),
        quotas={BudgetResource.NETWORK_READ: 6},
    )
    assert replay.reads == 1
    assert [r for r, _ in budgets[: len(tasks) + 1]] == {
        "before": [0, 0, 1],
        "after": [0, 1, 1],
        "never": [0, 1],
    }[stage]
    assert all(a[1] < b[1] for a, b in zip(budgets, budgets[1:], strict=False))
    with store.transaction(write=False) as tx:
        timeline = tx.diagnosis_events(CASE)
        assert sum(
            e.get("name") == "load_skill" and e.get("result", {}).get("status") == "LOADED"
            for e in timeline
        ) == int(stage != "never")
