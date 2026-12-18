"""Offline SDK regressions for replaying native history in Chat Completions."""

from copy import deepcopy
from json import dumps, loads

import pytest
from test_runtime_evaluation import CASE, diagnose
from test_runtime_p2a import ABSTAIN, finish
from test_runtime_provider import WAIT, Trace, assemble, completion, install_transport

from anthill.case.records import CaseStatus
from anthill.host.exceptions import ModelCallFailed
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

# .anthill/ctbench/20261215-005839-Q1/sdk/0025-response.json body.choices[0]
# and 0026-request.json body.messages[94]. Replace all but the last three words
# of both contents. 0026-response.json returned HTTP 400 for the empty array.
STOP_CHOICE = {
    "index": 0,
    "message": {"role": "assistant", "content": "[redacted] protocol not enabled"},
    "logprobs": None,
    "finish_reason": "stop",
}
REPLAY = {"role": "assistant", "content": "[redacted] protocol not enabled", "tool_calls": []}


async def test_archived_stop_replays_as_text_and_allows_result_and_finish(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "history.db")
    wires = []

    def respond(context):
        if len(wires) == 1:
            return []  # The captured SDK choice replaces this response.
        if len(wires) == 2:
            return [ABSTAIN]
        return [finish(context["projection"]["feedback"])]

    def replay_stop(context, payload):
        if len(wires) == 1:
            payload["choices"] = [deepcopy(STOP_CHOICE)]

    result, _ = await diagnose(store, monkeypatch, respond, submitted=wires, wire_reply=replay_stop)
    assert result.status is CaseStatus.ABSTAINED
    first, continued, final = wires
    assert not first["messages"][1:-1]
    for wire in (continued, final):
        history = wire["messages"][1:-1]
        assert history[0] == STOP_CHOICE["message"]
        assert "native_history" not in loads(wire["messages"][-1]["content"])["projection"]
    call, tool = final["messages"][-3:-1]
    assert call["tool_calls"][0]["function"]["name"] == "save_diagnosis"
    assert tool["role"] == "tool" and tool["tool_call_id"] == call["tool_calls"][0]["id"]
    with store.transaction(write=False) as tx:
        assert tx.history(CASE, tx.execution(CASE)[0])[0][0] == REPLAY


async def test_omission_only_changes_the_wire_copy_and_token_count_input(monkeypatch):
    history = [
        {"role": "assistant", "content": "No calls field"},
        deepcopy(REPLAY),
        {"role": "assistant", "tool_calls": [
            {"id": key, "type": "function", "function": {"name": "wait", "arguments": "{}"}}
            for key in ("a", "b")
        ]},
        {"role": "tool", "tool_call_id": "a", "content": "first"},
        {"role": "tool", "tool_call_id": "b", "content": "second"},
    ]
    context = {"instance_handle": "reader", "projection": {"native_history": history}}
    original = deepcopy(context)
    counted, validated, sent = [], [], []

    def count(messages, tools):
        counted.append(deepcopy(messages))
        return 20

    async def receive(request):
        sent.append(loads(request.content)["messages"])
        return completion(request)

    install_transport(monkeypatch, receive)
    model, definition = assemble(
        Trace(), validate_input=validated.append, provider_input_token_count=count,
    )
    await model.invoke(definition, context, WAIT, 500)
    assert context == original and validated == [original]
    assert counted == sent
    assert sent[0][1:-1] == [history[0], STOP_CHOICE["message"], *history[2:]]


@pytest.mark.parametrize("message", [
    {"role": "assistant", "tool_calls": []},
    {"role": "assistant", "content": "text", "tool_calls": None},
    {"role": "assistant", "content": "text", "tool_calls": {}},
    {"role": "assistant", "content": "text", "tool_calls": [None]},
    {"role": "assistant", "tool_calls": [
        {"id": "unanswered", "type": "function", "function": {"name": "wait", "arguments": "{}"}},
    ]},
    {"role": "user", "content": "text", "tool_calls": []},
    {"role": "tool", "content": "result", "tool_call_id": "orphan"},
])
async def test_invalid_history_fails_before_dispatch(monkeypatch, message):
    async def reject(request):
        pytest.fail("invalid history reached the transport")

    install_transport(monkeypatch, reject)
    trace = Trace()
    model, definition = assemble(trace)
    with pytest.raises(ModelCallFailed, match="INVALID_NATIVE_HISTORY") as failure:
        await model.invoke(definition, {"projection": {"native_history": [message]}}, WAIT, 500)
    assert failure.value.stage == "BEFORE_DISPATCH"
    assert not trace.events


async def test_sdk_cannot_reinsert_empty_calls_before_authority_check(monkeypatch):
    async def alter(request):
        wire = loads(request.content)
        wire["messages"][1]["tool_calls"] = []
        request._content = dumps(wire).encode()

    async def reject(request):
        pytest.fail("altered history reached the transport")

    install_transport(monkeypatch, reject, alter=alter)
    context = {"instance_handle": "reader", "projection": {"native_history": [deepcopy(REPLAY)]}}
    validated = []
    model, definition = assemble(Trace(), validate_input=validated.append)
    with pytest.raises(ModelCallFailed, match="SDK_WIRE_CONTENT_CHANGED"):
        await model.invoke(definition, context, WAIT, 500)
    assert not validated


@pytest.mark.parametrize("remaining", [1, 0, -1])
async def test_long_native_history_provider_boundary(monkeypatch, remaining):
    history = []
    for i in range(256):
        history.extend([
            {"role": "assistant", "tool_calls": [{
                "id": str(i), "type": "function",
                "function": {"name": "wait", "arguments": "{}"},
            }]},
            {"role": "tool", "tool_call_id": str(i), "content": "观测" * 64},
        ])
    counted, sent = [], []

    def count(messages, tools):
        assert messages[1:-1] == history and tools == WAIT
        counted.append(messages)
        return 500 - remaining

    async def receive(request):
        sent.append(loads(request.content))
        return completion(request)

    install_transport(monkeypatch, receive)
    model, definition = assemble(Trace(), provider_input_token_count=count)
    context = {"projection": {"native_history": history}}
    if remaining > 0:
        await model.invoke(definition, context, WAIT, 500)
        assert sent[0]["max_tokens"] == remaining
        assert sent[0]["messages"] == counted[0]
    else:
        with pytest.raises(ModelCallFailed, match="LLM_INPUT_LIMIT") as failure:
            await model.invoke(definition, context, WAIT, 500)
        assert failure.value.stage == "BEFORE_DISPATCH" and not sent
    assert len(counted) == 1
