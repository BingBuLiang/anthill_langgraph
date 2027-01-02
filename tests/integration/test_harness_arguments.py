"""Exercise the installed DSH SDK with offline Messages responses."""

import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from anthill.contracts.errors import ContractViolation
from anthill.host.harness import HarnessTools
from anthill.host.legacy_contract import NO_PROGRESS_LIMIT
from anthill.infrastructure.agent_backends.deepseek_live import LiveHarness
from anthill.infrastructure.agent_backends.harness import tool_batch
from anthill.infrastructure.agent_backends.messages_mock import completion


@pytest.fixture
def binary():
    binary = Path(os.environ.get("DSH_BIN", ".workspace/bin/dsh"))
    if not binary.exists():
        pytest.skip("requires local DSH CLI")
    return binary


async def test_bad_arguments_reject_whole_batch_then_regenerate(tmp_path, monkeypatch, binary):
    schema = dict(type="object", properties={"claims": {"type": "array"}}, required=["claims"])
    tools = HarnessTools(None, "case", {"test": SimpleNamespace(instructions="test")}, {}, None)
    tools.actor = "A4"
    tools.role = "test"
    tools.menu = {"update_claim": dict(name="update_claim", description="Save", parameters=schema)}
    tools.handoff = None
    tools.yielded = tools.initial = False
    tools.reminder = None
    invoke = AsyncMock(return_value={"status": "RECORDED"})
    monkeypatch.setattr(tools, "invoke", invoke)
    requests = []
    claim = ("update_claim", {"claims": []})

    async def post(client, url, *, headers, content):
        requests.append(json.loads(content))
        n = len(requests)
        if n == 1:
            data = "".join(completion(n, [claim, claim, claim], 10))
            data = data.replace(r'{\"claims\": []}', r'{\"claims\": ', 2)
        else:
            data = "".join(completion(n, claim if n == 2 else "done", 10))
        return httpx.Response(200, text=data, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    with LiveHarness(binary, "offline", tmp_path) as model:
        await model.run_session(tools, "test", None)
    assert tools.stalled == {"A4": 1}
    assert len(requests) == 3
    results = requests[1]["messages"][-1]["content"]
    assert len(results) == 3
    assert all("REJECTED" in str(item) for item in results)
    feedback = results[0]["content"][0]["text"]
    assert "INVALID_TOOL_ARGUMENTS" in feedback
    assert "update_claim" in feedback and "column" in feedback
    assert "tool_1_0" in feedback and "tool_1_1" in feedback
    assert "regenerate" in feedback
    invoke.assert_awaited_once()
    assert invoke.await_args is not None
    assert invoke.await_args.args[0] == [(*claim, "tool_2_0")]


def stream(raw):
    data = "".join(completion(1, ("update_claim", {}), 10))
    return data.replace('"partial_json": "{}"', '"partial_json": ' + json.dumps(raw))


@pytest.mark.parametrize("suffix", ["}", "]}", "}]}"])
def test_missing_closers(suffix):
    args = {"claims": [{"text": 'quoted " } ] \\ [ {'}]}
    raw = json.dumps(args)
    assert raw.endswith(suffix)
    assert tool_batch(stream(raw[:-len(suffix)]), {"update_claim"}) == [
        ("update_claim", args, "tool_1_0")
    ]


@pytest.mark.parametrize("raw", [
    '{"x": "unfinished', '{"x":', '{"x": [1,', '{"x": [1}', '{"x": 2 "y": 1',
])
def test_no_guessing(raw):
    with pytest.raises(json.JSONDecodeError):
        tool_batch(stream(raw), {"update_claim"})


def test_no_repair_on_token_limit():
    with pytest.raises(ContractViolation, match="INCOMPLETE_MODEL_RESPONSE"):
        tool_batch(stream('{"x": 1').replace('"stop_reason": "tool_use"',
                                             '"stop_reason": "max_tokens"'), {"update_claim"})


def test_rejections_share_progress_limit():
    tools = HarnessTools(None, "case", {}, {}, None)
    tools.actor = "A4"
    tools.progressed = True
    tools.stalled["A4"] = NO_PROGRESS_LIMIT - 2
    feedback = tools.reject_arguments(["bad"])
    assert feedback["stall_feedback"]["remaining_corrections"] == 1
    with pytest.raises(ContractViolation, match="EXECUTION_LOOP_STALLED"):
        tools.reject_arguments(["bad2"])


async def test_repair_and_rejection_preserve_host_delivery(tmp_path, binary, monkeypatch):
    from test_harness_topology import CASE, MASTER, VRRP, Offline, run

    requests = []
    record = ("record_evidence", dict(path="EXAMPLE/display_vrrp_verbose.txt",
                                      line_ranges=[[1, 3]]))

    async def post(client, url, *, headers, content):
        requests.append(json.loads(content))
        n = len(requests)
        action = record if n <= 4 else "done"
        data = "".join(completion(n, action, 10))
        if n in (1, 3):
            data = data.replace(']]}', '],')
        elif n == 2:
            data = data.replace(']]}', ']')
        return httpx.Response(200, text=data, request=httpx.Request("POST", url))

    async def session(self, tools, prompt, charge):
        with LiveHarness(binary, "offline", tmp_path) as model:
            await model.run_session(tools, prompt, None)
        raise TimeoutError  # End the offline script after the last callback.

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    monkeypatch.setattr(Offline, "run_session", session)
    store, _ = await run(tmp_path, {"EXAMPLE": {VRRP: MASTER}}, [], mode="disabled")
    assert len(requests) == 5
    assert "INVALID_TOOL_ARGUMENTS" in str(requests[1]["messages"][-1])
    assert "INVALID_TOOL_ARGUMENTS" in str(requests[3]["messages"][-1])
    with store.transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
    actions = [e for e in events if e["kind"] == "action"]
    assert [e["name"] for e in actions] == ["record_evidence"] * 2
    assert actions[0]["outcome"] == "EXECUTED"
    replies = [e["payload"] for e in events if e["kind"] == "provider_response"]
    assert isinstance(replies[-1], dict) and replies[-1]["acknowledged_feedback"]
    trace = [json.loads(line) for line in (tmp_path / "dsh.jsonl").read_text().splitlines()]
    repair, = [e for e in trace if e["kind"] == "tool_argument_repair"]
    assert repair["data"]["suffixes"] == {"0": "]}"}
