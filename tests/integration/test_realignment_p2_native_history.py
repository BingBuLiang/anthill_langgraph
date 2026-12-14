"""Persistent per-role history across repeated native provider IDs and explicit REPORTs."""

from collections import Counter, defaultdict

from test_interaction_c0_native_wire import assert_native_history, diagnose, response

from anthill.ctbench import CTBenchCase
from anthill.ctbench.client import HTTPReply
from anthill.ctbench.session import CTBenchEnvironment
from anthill.host.resources import BudgetResource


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
        from test_runtime_evaluation import feedback_from_wire
        actor = ctx["instance_handle"]
        counts[actor] += 1
        if ctx["inbound"]:
            assert actor == "diagnosis.scoping"
            if counts[actor] == 2:
                for event in ctx["events"]:
                    message = event["message"]
                    children[message["message_id"]] = message
                assert set(ctx["inbound"]) == set(children)
                assert feedback_from_wire(ctx, body)
                return response(("query_topology", {}))
            [local] = feedback_from_wire(ctx, body)
            assert "actor" not in local and local["name"] == "query_topology" and local["outcome"] == "EXECUTED"
            return response(*(
                ("report", {"request_id": ref, "content": children[ref]["content"] + " answered."})
                for ref in ctx["inbound"]
            ), ("wait", {}))
        if ctx["capability"] == "diagnosis.scoping":
            return response(("handoff", {
                "receiver": "diagnosis.general", "content": "Continue.",
            }), ("wait", {}))
        if counts[actor] == 1:
            return response(
                ("request", {"receiver": "diagnosis.scoping", "content": "First task."}),
                ("request", {"receiver": "diagnosis.scoping", "content": "Second task."}),
                ("wait", {}),
            )
        return response(("wait", {}))

    result, store, wires = await diagnose(tmp_path, monkeypatch, environment, scenario, provider)
    assert len(children) == 2 and "PRIVATE_REASONING" not in str(wires)
    with store.transaction(write=False) as tx:
        deliveries = defaultdict(list)
        for body, ctx in wires:
            if "capability" not in ctx:
                continue
            actor = ctx["instance_handle"]
            prior = tx.history(result.case_id, actor)[:len(deliveries[actor])]
            assert len(prior) == len(deliveries[actor])
            assert_native_history(body, actor, prior, deliveries[actor])
            deliveries[actor].append([
                {k: v for k, v in item.items() if k != "sequence"} for item in ctx["events"]
            ])
        assert {role: len(rows) for role, rows in deliveries.items()} == counts
        assert not tx.relations(result.case_id)
        ledger = tx.budget(result.case_id)[1]
        assert ledger.used[BudgetResource.LLM_CALL] == len(wires)
        assert not ledger.reservations
        events = tx.diagnosis_events(result.case_id)
        receipts = [e for e in events if e["kind"] == "closed"]
        assert {e["request_id"] for e in receipts} == {m["message_id"] for m in children.values()}
        assert {e["outcome"] for e in receipts} == {"REPORTED"}
        actor = "diagnosis.scoping"
        history = tx.history(result.case_id, actor)
        assert len(history) == 3
        assert all(reply["tool_calls"][0]["id"] == "call-0" for reply, _ in history)
        assert {action["actor"] for _, batch in history for action in batch} == {actor}
        assert len({action["turn"] for _, batch in history for action in batch}) == 3
        assert "PRIVATE_REASONING" not in str(events)
