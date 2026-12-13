import json
from time import monotonic

import httpx
import openai
import pytest

from anthill.agents.registry import AgentRoleRegistry
from anthill.diagnosis.agents.structured import ModelCallFailed

from anthill.case.budget import BudgetLedger
from anthill.contracts.enums import BudgetResource
from anthill.diagnosis.agents.structured import MeteredStructuredModel
from anthill.infrastructure.agent_backends.structured_openai import OpenAIStructuredModel


class Trace:
    case_id = "case"

    def __init__(self):
        self.events = []

    def append(self, kind, payload):
        self.events.append((kind, payload))


async def test_native_tool_roundtrip_and_budget(monkeypatch):
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        message = (
            {"role": "assistant", "content": None, "reasoning_content": "thinking",
             "tool_calls": [{"id": "call_1", "type": "function", "function": {
                 "name": "read", "arguments": '{"device":"r1"}'}}]}
            if len(requests) == 1 else {"role": "assistant", "content": "done"}
        )
        return httpx.Response(200, json={"id": "result", "object": "chat.completion",
            "created": 1, "model": "model", "choices": [{"index": 0,
                "finish_reason": "tool_calls" if len(requests) == 1 else "stop",
                "message": message}], "usage": {"prompt_tokens": 1,
                    "completion_tokens": 2, "total_tokens": 3}})

    real_client = openai.AsyncOpenAI
    monkeypatch.setattr(openai, "AsyncOpenAI", lambda **kw: real_client(
        **kw, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler))))
    trace = Trace()
    backend = OpenAIStructuredModel(trace, api_key="key", base_url="https://api.deepseek.com",
                                    model="model", roles=AgentRoleRegistry.from_package())
    budget = BudgetLedger({BudgetResource.LLM_CALL: 3})
    model = MeteredStructuredModel(backend, budget, monotonic() + 60, None)
    messages = [{"role": "user", "content": "inspect"}]
    tools = [{"type": "function", "function": {"name": "read", "parameters": {
        "type": "object", "properties": {"device": {"type": "string"}}}}}]
    assistant = await model.propose_tools("diagnosis.scoping", "instructions", messages, tools)
    assert assistant["tool_calls"][0]["id"] == "call_1"
    assert assistant["reasoning_content"] == "thinking"
    messages += [assistant, {"role": "tool", "tool_call_id": "call_1", "content": "ok"}]
    result = await model.propose_tools("diagnosis.scoping", "instructions", messages, tools)
    assert result["content"] == "done"
    assert requests[1]["messages"][2:] == messages[1:]
    assert requests[0]["tools"] == tools
    assert "response_format" not in requests[0]
    assert requests[0]["thinking"] == {"type": "enabled"}
    assert requests[0]["max_tokens"] == 16000
    assert budget.available(BudgetResource.LLM_CALL) == 1
    assert [kind for kind, _ in trace.events] == ["llm_started", "llm_finished"] * 2
    assert trace.events[1][1]["finish_reason"] == "tool_calls"


@pytest.mark.parametrize("base_url,role,expected", [
    (None, "diagnosis.general", False),
    (None, "diagnosis.verifier", False),
    ("https://api.openai.com/v1", "diagnosis.general", False),
    ("https://api.openai.com/v1", "diagnosis.scoping", None),
    ("https://api.deepseek.com", "diagnosis.general", None),
    ("https://api.deepseek.com", "diagnosis.verifier", None),
    ("https://example.com/v1", "diagnosis.general", None),
])
async def test_parallel_tool_calls_only_on_supported_single_action_path(monkeypatch, base_url, role, expected):
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={"id": "result", "object": "chat.completion",
            "created": 1, "model": "model", "choices": [{"index": 0,
                "finish_reason": "stop", "message": {"role": "assistant", "content": "done"}}]})

    real_client = openai.AsyncOpenAI
    monkeypatch.setattr(openai, "AsyncOpenAI", lambda **kw: real_client(
        **kw, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler))))
    backend = OpenAIStructuredModel(
        Trace(), api_key="key", base_url=base_url, model="model",
        roles=AgentRoleRegistry.from_package(),
    )
    await backend.propose_tools(role, "instructions", [{"role": "user", "content": "go"}], [])
    if expected is None:
        assert "parallel_tool_calls" not in requests[0]
    else:
        assert requests[0]["parallel_tool_calls"] is expected


async def test_scoping_transport_failure_never_replays_sensitive_tool_result(monkeypatch):
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        return httpx.Response(503, json={"error": {"message": "unavailable"}})

    real_client = openai.AsyncOpenAI
    monkeypatch.setattr(openai, "AsyncOpenAI", lambda **kw: real_client(
        **kw, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler))))
    trace = Trace()
    backend = OpenAIStructuredModel(
        trace, api_key="key", base_url="https://example.com", model="model",
        roles=AgentRoleRegistry.from_package(),
    )
    from native_tool_fixture import native_call

    messages = [
        native_call("read", {}, call_id="call"),
        {"role": "tool", "tool_call_id": "call", "content": "restricted text"},
    ]
    with pytest.raises(ModelCallFailed, match="TOOL_RESULT_CORRELATION_INVALID"):
        await backend.propose_tools(
            "diagnosis.scoping", "instructions", [messages[0], {**messages[1], "tool_call_id": "wrong"}], [],
        )
    assert requests == []
    with pytest.raises(ModelCallFailed):
        await backend.propose_tools("diagnosis.scoping", "instructions", messages, [])
    assert len(requests) == 1
    assert requests[0]["messages"][-1]["content"] == "restricted text"
    assert not any(kind == "llm_retry" for kind, _ in trace.events)


async def test_native_input_fit_accounts_for_tool_history_and_output_tokens(monkeypatch):
    from anthill.diagnosis.agents.structured import ModelDelivery, invoke_with_delivery

    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={
            "id": "result", "object": "chat.completion", "created": 1, "model": "fixture",
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": "done"}}],
        })

    client = openai.AsyncOpenAI
    monkeypatch.setattr(openai, "AsyncOpenAI", lambda **options: client(
        **options, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    ))
    backend = OpenAIStructuredModel(
        Trace(), api_key="fixture", base_url="https://api.deepseek.com", model="fixture",
        roles=AgentRoleRegistry.from_package(), context_limit_tokens=17000,
        provider_input_token_count=lambda messages, tools: 1001 if "界" in messages[-1]["content"] else 1000,

    )
    role = "diagnosis.scoping"
    tools = [{"type": "function", "function": {"name": "read", "description": "read" * 50,
                                              "parameters": {"type": "object"}}}]
    instructions = "Read only. " * 20
    messages = [{"role": "user", "content": "metadata"}]

    def prepare(original, fits):
        assert fits(original)
        assert not fits([{"role": "user", "content": "界" * 400}])
        return original

    delivery = ModelDelivery(role, "test-context", lambda *_: None, prepare=prepare)
    await invoke_with_delivery(
        backend.propose_tools(role, instructions, messages, tools),
        delivery, messages, managed=True, native=True,
    )
    assert requests[0]["max_tokens"] == 16000 and requests[0]["tools"] == tools
    with pytest.raises(ModelCallFailed, match="LLM_INPUT_LIMIT"):
        await backend.propose_tools(role, instructions, [{"role": "user", "content": "界" * 400}], tools)
    assert len(requests) == 1

@pytest.mark.parametrize("body_len, limit, provider_error", [
    (200_001, None, False), (200_001, 200_000, False), (2_000_001, None, False),
    (200_001, None, True),
])
async def test_application_bytes_independent_of_unavailable_provider_count(
    monkeypatch, body_len, limit, provider_error,
):
    trace = Trace()
    sent = []

    def handler(request):
        sent.append(len(request.content))
        if provider_error:
            return httpx.Response(400, json={"error": {
                "code": "context_length_exceeded", "message": "fixture provider limit",
            }})
        return httpx.Response(200, json={
            "id": "result", "object": "chat.completion", "created": 1, "model": "fixture",
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": "done"}}],
        })

    client = openai.AsyncOpenAI
    monkeypatch.setattr(openai, "AsyncOpenAI", lambda **options: client(
        **options, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False),
    ))
    backend = OpenAIStructuredModel(
        trace, api_key="fixture", base_url="https://mock.invalid", model="fixture",
        roles=AgentRoleRegistry.from_package(), max_input_bytes=limit, context_limit_tokens=1,
    )
    message = [{"role": "user", "content": "x" * body_len}]
    if limit is not None or body_len > 2_000_000:
        with pytest.raises(ModelCallFailed, match="LLM_INPUT_LIMIT"):
            await backend.propose_tools("diagnosis.scoping", "instructions", message, [])
        assert not sent
    elif provider_error:
        with pytest.raises(ModelCallFailed, match="PROVIDER_CONTEXT_LIMIT") as exc:
            await backend.propose_tools("diagnosis.scoping", "instructions", message, [])
        assert not exc.value.retryable
        assert len(sent) == 1
    else:
        await backend.propose_tools("diagnosis.scoping", "instructions", message, [])
        assert len(sent) == 1
        [started] = [payload for kind, payload in trace.events if kind == "llm_started"]
        assert started["provider_preflight"] == "UNKNOWN"
        assert started["application_limit_bytes"] == 2_000_000
        assert 200_000 < started["application_measured_bytes"] < sent[0]
