"""Current scope and permissions derive from the task, not a historical role snapshot."""

from test_p2_material_visibility import COMMAND, READ_POLICY, Replay
from test_runtime_evaluation import CASE, WAIT, diagnose

from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.capabilities import CapabilityRegistry


async def test_scoping_wire_does_not_receive_unauthorized_device_views(tmp_path, monkeypatch):
    replay = Replay()
    store = SQLiteDomainStore(tmp_path / "scope.db")
    turns = []

    def respond(ctx):
        turns.append(ctx)
        if len(turns) == 1:
            return [("query_topology", {"mode": "LIST_COMMANDS", "device": "OTHER"})]
        if len(turns) == 2:
            [denied] = ctx["workbench"]["feedback"]
            assert denied["outcome"] == "REJECTED"
            return [("query_topology", {"mode": "LIST_COMMANDS", "device": "EXAMPLE"})]
        if len(turns) == 3:
            [visible] = ctx["workbench"]["feedback"]
            assert visible["result"]["commands"] == [COMMAND]
        return [WAIT]

    await diagnose(
        store, monkeypatch, respond, root="diagnosis.scoping",
        environment=replay.environment(), host_policy=READ_POLICY,
        capabilities=CapabilityRegistry(()),
    )
    assert len(turns) >= 3 and replay.reads == 0
    with store.transaction(write=False) as tx:
        assert tx.get(CASE).task.readable_devices == {"EXAMPLE"}
        assert tx.scope(CASE).observation_targets == {"EXAMPLE"}
        assert not tx.observations(CASE)
