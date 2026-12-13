"""Real gateway and evidence access quotas across finite and uncapped Cases."""

from collections import Counter

import pytest
from test_p30_nested_resource_budget import READ, ReadEnvironment
from test_runtime_evaluation import CASE, WAIT, diagnose

from anthill.contracts.enums import BudgetResource as Budget
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


@pytest.mark.parametrize("read_cap,access_cap", [(None, None), (24, 64), (4, 8), (0, 0)])
async def test_read_and_evidence_access_counts_cross_historical_caps(
    tmp_path, monkeypatch, read_cap, access_cap,
):
    store = SQLiteDomainStore(tmp_path / "state.db")
    env = ReadEnvironment()
    wire_counts = Counter()

    def respond(ctx):
        actor = ctx["instance_handle"]
        wire_counts[actor] += 1
        n = wire_counts[actor]
        if n <= 2:
            return [READ] * 13
        if n <= 7 and (materials := ctx["workbench"]["evidence_summary"]):
            return [("inspect_evidence", {"ref": materials[0]["evidence_id"]})] * 15
        return [WAIT]

    result, wires = await diagnose(
        store, monkeypatch, respond, environment=env,
        quotas={Budget.NETWORK_READ: read_cap, Budget.EVIDENCE_ACCESS: access_cap},
    )
    expected_reads = 26 if read_cap is None else read_cap
    expected_access = 75 if access_cap is None else access_cap
    assert not result.diagnosis_result and len(env.backend.calls) == expected_reads
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        _, ledger = tx.budget(CASE, "execution")
        assert len(tx.observations(CASE)) == expected_reads
        assert ledger.used.get(Budget.NETWORK_READ, 0) == expected_reads
        assert ledger.used.get(Budget.EVIDENCE_ACCESS, 0) == expected_access
        assert ledger.limits[Budget.NETWORK_READ] == read_cap
        assert ledger.limits[Budget.EVIDENCE_ACCESS] == access_cap
        assert ledger.limits[Budget.LLM_CALL] == 36 and not ledger.reservations
        assert ledger.used[Budget.LLM_CALL] == len(wires)
        calls = [e for e in tx.diagnosis_events(CASE) if e["kind"] == "action"]
        read_actions = [e for e in calls if e["name"] == "read_network"]
        access_actions = [e for e in calls if e["name"] == "inspect_evidence"]
        assert len(read_actions) == 26
        assert sum(e["outcome"] == "EXECUTED" for e in read_actions) == expected_reads
        assert sum(e["outcome"] == "EXECUTED" for e in access_actions) == expected_access
