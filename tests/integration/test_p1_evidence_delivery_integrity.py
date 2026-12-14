"""Independent native tool outcomes never turn an unauthorized read into evidence."""

import pytest
from test_p2_material_visibility import MARKER, READ, READ_POLICY, Replay
from test_runtime_evaluation import CASE, WAIT, diagnose

from anthill.host.resources import BudgetResource
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.capabilities import CapabilityRegistry


@pytest.mark.parametrize("bad_first", (True, False))
async def test_mixed_read_batch_keeps_actual_outcomes_and_scope(tmp_path, monkeypatch, bad_first):
    replay = Replay()
    store = SQLiteDomainStore(tmp_path / "read-batch.db")
    denied = ("read_cli", {**READ[1], "device": "OTHER"})
    replies = ([denied, READ] if bad_first else [READ, denied])
    turns = []

    def respond(ctx):
        turns.append(ctx)
        if len(turns) == 1:
            return replies
        if len(turns) == 2:
            feedback = ctx["workbench"]["feedback"]
            assert len(feedback) == 2
            valid, invalid = (feedback[::-1] if bad_first else feedback)
            assert valid["outcome"] == "EXECUTED" and invalid["outcome"] == "REJECTED"
            assert valid["result"]["physical_reads"] == 1
            assert invalid["result"]["status"] == "REJECTED"
            assert not {"observation_id", "material_ref", "text", "physical_reads"} & invalid["result"].keys()
        assert MARKER not in str(ctx)
        return [WAIT]

    await diagnose(
        store, monkeypatch, respond, environment=replay.environment(),
        host_policy=READ_POLICY, capabilities=CapabilityRegistry(()),
    )
    assert replay.reads == 1 and len(turns) >= 2
    with store.transaction(write=False) as tx:
        [saved] = tx.observations(CASE)
        assert saved.device == "EXAMPLE"
        _, budget = tx.budget(CASE)
        assert budget.used[BudgetResource.NETWORK_READ] == 1
        assert budget.used.get(BudgetResource.MODEL_RAW_BYTES, 0) == 0
