"""First receipt, read reuse and finite-resource checks at the real execution boundary."""

import json

import pytest
from test_p2_material_visibility import READ, Replay
from test_realignment_p4b_execution import recorded
from test_runtime_evaluation import CASE, feedback_from_wire
from test_runtime_p2a import ABSTAIN, finish

from anthill.case.records import CaseStatus
from anthill.ctbench.client import HTTPReply
from anthill.ctbench.session import CTBenchEnvironment
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


@pytest.mark.parametrize("illegal", [True, False])
async def test_learn_and_two_independent_observes_in_one_batch(tmp_path, monkeypatch, illegal):
    store = SQLiteDomainStore(tmp_path / "mixed.db")
    second_command = "display interface description"
    class TwoCaptures(Replay):
        def environment(self):
            return CTBenchEnvironment(self, 98, {"EXAMPLE": (READ[1]["command"], second_command)})

        async def request(self, path, payload=None):
            if payload and payload.get("command") == second_command:
                assert payload["device_name"] == "EXAMPLE"
                self.reads += 1
                return HTTPReply(200, json.dumps({
                    "status": "success", "device_name": "EXAMPLE", "command_executed": second_command,
                    "result": "A second, separate static capture.\n",
                }).encode())
            return await super().request(path, payload)

    replay = TwoCaptures()
    second = ("read_cli", READ[1] | ({"device": "UNAUTHORIZED"} if illegal else {"command": second_command}))
    submitted = []
    calls = 0

    def respond(ctx):
        nonlocal calls
        calls += 1
        items = feedback_from_wire(ctx, submitted[-1])
        if calls == 1:
            return [("load_skill", {"skill_id": "diagnostic.ospf"}), READ, second]
        if calls == 2:
            assert [row["ordinal"] for row in items] == [0, 1, 2]
            assert items[0]["result"]["status"] == "LOADED"
            assert items[2]["outcome"] == ("REJECTED" if illegal else "EXECUTED")
            assert items[1]["outcome"] == "EXECUTED"
            return [ABSTAIN]
        return [finish(items)]

    result, _ = await recorded(store, monkeypatch, replay, respond, submitted=submitted)
    assert result.status == CaseStatus.ABSTAINED
    with store.transaction(write=False) as tx:
        assert replay.reads == len(tx.observations(CASE)) == (1 if illegal else 2)
