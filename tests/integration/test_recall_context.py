"""Recall only the caller's completed actions, with usable archive selectors."""

import json

import pytest
from test_ca_a_structural_discovery import read, run_captures
from test_context_second_pass import results
from test_runtime_evaluation import CASE
from test_runtime_p2a import ABSTAIN, finish

from anthill.agents.registry import AgentRoleRegistry
from anthill.context.history import _recall_cli
from anthill.context.recall import turn_refs
from anthill.host.budget import BudgetResource
from anthill.host.history import record_reply
from anthill.host.instances import create_agent
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from tests.archive_fixture import archive_case


@pytest.mark.parametrize("size", [8192, 9258])
async def test_recall_cli_and_search_on_wire(tmp_path, monkeypatch, size):
    store = SQLiteDomainStore(tmp_path / "recall.db")
    data = "HRP\n" * 20 + "x" * (size - 80)
    wires = []
    cli = read("ip addr")
    search = {"observations": ["O1"], "query": "HRP", "page": 2}

    def respond(ctx):
        n = len(wires)
        if n == 1:
            return [cli]
        if n == 2:
            return [("search_observations", {**search, "purpose": "Locate HRP."})]
        if n == 3:
            return [("recall_context", {"purpose": "Recheck prior findings.", "ref": "history"})]
        if n == 4:
            directory = ctx["projection"]["feedback"][0]["result"]
            assert directory["history"] == [
                {"ref": "T1", "actions": [{
                    "name": "read_cli", "outcome": "EXECUTED", "observation_id": "O1",
                    "device": "EXAMPLE", "command": "ip addr",
                }]},
                {"ref": "T2", "actions": [{
                    "name": "search_observations", "outcome": "EXECUTED", **search,
                }]},
            ]
            return [("recall_context", {"purpose": "Recheck prior findings.", "ref": ref}) for ref in ("T1", "T2")]
        if n == 5:
            first, second = [json.loads(m["content"])["result"] for m in wires[-1]["messages"]
                             if m["role"] == "tool"][-2:]
            assert [first["ref"], second["ref"]] == ["T1", "T2"]
            for page in (first, second):
                assert set(page) == {"ref", "new_knowledge", "actions", "remaining"}
                assert not page["new_knowledge"] and not page["remaining"]
                assert set(page["actions"][0]) == {"name", "outcome", "arguments", "result"}
            [action] = first["actions"]
            assert action["arguments"] == cli[1]
            value = action["result"]
            assert value["read_observation"] == {"observation": "O1", "byte_range": [0, 8192]}
            assert value["output_complete"] is (size == 8192)
            assert not {"material_ref", "raw_delivery", "physical_reads", "text"} & value.keys()
            [action] = second["actions"]
            assert action["arguments"] == {**search, "purpose": "Locate HRP."}
            assert action["result"]["matches"] == [
                {"line": i, "read": {"observation": "O1", "lines": [i - 1, i + 1]}}
                for i in range(11, 21)
            ]
            assert action["result"]["next_page"] is None
            if size > 8192:
                assert value["continuation"] == {"observation": "O1", "byte_range": [8192, size]}
                return [("read_observation", {**value["continuation"], "purpose": "Verify output."})]
            assert "continuation" not in value
            return [ABSTAIN]
        if n == 6 and size > 8192:
            assert ctx["projection"]["feedback"][0]["result"]["text"] == data[8192:]
            return [ABSTAIN]
        return [finish(ctx["projection"]["feedback"])]

    _, _, reads = await run_captures(
        store, monkeypatch, respond, {"EXAMPLE": {"ip addr": data}}, submitted=wires,
    )
    assert len(wires) >= 6 and reads == [("EXAMPLE", "ip addr")]
    with store.transaction(write=False) as tx:
        assert tx.budget(CASE)[1].used[BudgetResource.MODEL_RAW_BYTES] == size


async def test_recall_refs_survive_restart_and_stay_local(tmp_path):
    store = SQLiteDomainStore(tmp_path / "refs.db")
    record, call, context, actor, _ = archive_case(store)
    case = record().case_id
    action = await call("search_observations", query="missing")
    with store.transaction() as tx:
        other = create_agent(tx, case, AgentRoleRegistry.from_package().get("diagnosis.verifier"),
                             task_id="T0", hypothesis_id="hyp:other").agent_id
        tx.claim_turn(case, other, "foreign")
        record_reply(tx, case, other, "foreign", {"role": "assistant", "content": "private"})
        tx.end_turn(case, "foreign")
    for ref in ("foreign", "T0", "T99"):
        assert (await call("recall_context", ref=ref))["reason_code"] == "RECALL_UNAVAILABLE"
    with SQLiteDomainStore(store.path).transaction(write=False) as tx:
        assert turn_refs(tx, case, other) == {"foreign": "T1"}
        assert turn_refs(tx, case, actor)[action["turn"]] == "T1"
    for ref in ("T1", action["turn"]):
        await call("recall_context", ref=ref)
    first, legacy = results(context())[-2:]
    assert first == legacy and first["result"]["ref"] == "T1"
    result = first["result"]["actions"][0]["result"]
    assert not result["matches"] and "entire archived output" in result["meaning"]
    with store.transaction() as tx:
        tx.record(case, kind="runtime_epochs", config_epoch="other", state_epoch="state")
    await call("recall_context", ref="T1")
    [stale] = results(context())[-1]["result"]["actions"]
    assert stale["status"] == "HISTORICAL_SOURCE_UNAVAILABLE" and "result" not in stale


def test_recall_cli_uses_only_receipts_for_this_action(tmp_path):
    store = SQLiteDomainStore(tmp_path / "partial.db")
    record, _, _, actor, _ = archive_case(store)
    case = record().case_id
    source = dict(observation_id="O1", status="SUCCEEDED", captured_bytes=16, start_byte=0,
                  end_byte=16, text="alpha beta gamma", material_ref="window:O1:0:16")
    event = dict(turn="original", ordinal=1, result=source)
    with store.transaction() as tx:
        for ordinal, end in [(0, 16), (1, 5)]:
            pin = f"window:O1:0:{end}"
            tx.record(case, kind="material_delivered", actor=actor, refs=[pin], raw_spans=[pin],
                      origins=[["original", ordinal, pin]])
        result = _recall_cli(tx, case, actor, event, source.copy())
        assert not result["output_complete"]
        assert result["read_observation"]["byte_range"] == [0, 5]
        assert result["continuation"]["byte_range"] == [5, 16]
        failed = _recall_cli(tx, case, actor, event, {"status": "TIMED_OUT"})
        assert not failed["output_complete"] and "read_observation" not in failed
        assert "continuation" not in failed


async def test_recall_multisource_locators_without_raw_delivery(tmp_path):
    store = SQLiteDomainStore(tmp_path / "multi.db")
    record, call, context, _, _ = archive_case(store, quotas={BudgetResource.MODEL_RAW_BYTES: 0})
    record(data=b"HRP-12\n")
    record("O2", b"header\nhrp-23\n", truncated=True)
    args = dict(purpose="Locate HRP.", observations=["O1", "O2"], query=r"hrp-\d+", regex=True, ignore_case=True)
    await call("search_observations", **args)
    await call("recall_context", ref="T1")
    [action] = results(context())[-1]["result"]["actions"]
    assert action["arguments"] == args
    value = action["result"]
    assert value["matching"] == "regex" and value["ignore_case"] and value["truncated"]
    assert not {"scanned_range", "scanned_ranges", "observation"} & value.keys()
    assert value["matches"] == [
        {"line": 1, "read": {"observation": "O1", "lines": [1, 2]}},
        {"line": 2, "read": {"observation": "O2", "lines": [1, 3]}},
    ]
