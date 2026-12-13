"""Current per-instance history, tested across actual native calls with reused IDs."""

from collections import Counter

from test_interaction_c0_native_wire import diagnose, response

from anthill.contracts.enums import BudgetResource
from anthill.ctbench import CTBenchCase
from anthill.ctbench.client import HTTPReply
from anthill.ctbench.session import CTBenchEnvironment


async def test_actual_sdk_reuse_of_provider_ids_keeps_private_history_and_unique_returns(
    tmp_path, monkeypatch,
):
    class Replay:
        async def request(self, path, payload=None):
            if path == "/ip/health":
                return HTTPReply(200, b'{"status":"ok"}')
            if path.endswith("get_devices_list"):
                return HTTPReply(
                    200, b'{"status":"success","question_id":98,'
                    b'"devices":["EXAMPLE"],"device_count":1}',
                )
            raise AssertionError("the history regression does not execute physical reads")

    environment = CTBenchEnvironment(Replay(), 98, {"EXAMPLE": ("display interface brief",)})
    scenario = CTBenchCase(98, "offline-history", "Traffic from EXAMPLE cannot reach 192.0.2.10.")
    counts = Counter()
    children = {}

    async def provider(body, ctx):
        actor = ctx["instance_handle"]
        counts[actor] += 1
        if ctx["inbound"]:
            if counts[actor] == 1:
                [message] = [e["message"] for e in ctx["events"] if "message" in e]
                children[actor] = message
            received = children[actor]
            assert [m["role"] for m in body["messages"]] == ["system", "user"]
            if counts[actor] == 1:
                assert not ctx["workbench"]["feedback"]
                return response(("query_topology", {"mode": "LIST_DEVICES"}))
            [local] = ctx["workbench"]["feedback"]
            assert local["actor"] == actor and local["outcome"] == "EXECUTED"
            return response(("report", {"content": received["content"] + " answered."}))
        if ctx["capability"] == "diagnosis.scoping":
            return response(("handoff", {
                "receiver": "diagnosis.general", "content": "Continue.",
            }))
        if counts[actor] == 1:
            return response(
                ("request", {"receiver": "diagnosis.scoping", "content": "First task."}),
                ("request", {"receiver": "diagnosis.scoping", "content": "Second task."}),
                ("wait", {}),
            )
        return response(("wait", {}))

    result, store, wires = await diagnose(tmp_path, monkeypatch, environment, scenario, provider)
    assert len(children) == 2
    with store.transaction(write=False) as tx:
        assert not tx.relations(result.case_id)
        ledger = tx.budget(result.case_id, "execution")[1]
        assert ledger.used[BudgetResource.LLM_CALL] == len(wires)
        assert not ledger.reservations
        events = tx.diagnosis_events(result.case_id)
        receipts = [e for e in events if e["kind"] == "closed"]
        assert {e["request_id"] for e in receipts} == {m["message_id"] for m in children.values()}
        assert {e["outcome"] for e in receipts} == {"REPORTED"}
        for actor in children:
            history = tx.history(result.case_id, actor)
            assert len(history) == 2
            assert all(reply["tool_calls"][0]["id"] == "call-0" for reply, _ in history)
            assert {action["actor"] for _, batch in history for action in batch} == {actor}
            assert len({action["turn"] for _, batch in history for action in batch}) == 2
        assert "PRIVATE_REASONING" not in str(events)
