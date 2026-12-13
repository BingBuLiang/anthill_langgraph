"""Exercise the production Provider over real SDK serialization without any network."""

import json

import httpx
import openai
import pytest

from anthill.agents.registry import AgentRoleRegistry
from anthill.agents.scoping.merge import TaskInterpretationProposal
from anthill.contracts.errors import PermissionDenied
from anthill.host.exceptions import ModelCallFailed
from anthill.infrastructure.agent_backends.structured_openai import OpenAIStructuredModel

KEY = "fixture-api-key-not-on-wire"
ROLE = "diagnosis.general"
WAIT = [{"type": "function", "function": {"name": "wait", "parameters": {"type": "object"}}}]


class Trace:
    case_id = "case:offline"

    def __init__(self):
        self.events = []

    def append(self, kind, payload):
        self.events.append((kind, payload))


def install_transport(monkeypatch, handler, *, alter=None):
    constructor = openai.AsyncOpenAI

    def with_transport(*args, **kwargs):
        client = kwargs["http_client"]
        assert kwargs["max_retries"] == 0
        hooks = {name: list(values) for name, values in client.event_hooks.items()}
        if alter is not None:
            hooks["request"].insert(0, alter)
        kwargs["http_client"] = httpx.AsyncClient(
            transport=httpx.MockTransport(handler), event_hooks=hooks, trust_env=False,
        )
        return constructor(*args, **kwargs)

    monkeypatch.setattr(openai, "AsyncOpenAI", with_transport)


def assemble(trace, **options):
    roles = AgentRoleRegistry.from_package()
    return OpenAIStructuredModel(
        trace, api_key=KEY, base_url="https://provider.invalid/v1", model="local-fixture",
        roles=roles, context_limit_tokens=500, **options,
    ), roles.get(ROLE)


def completion(request, *, finish="tool_calls", usage=None):
    return httpx.Response(200, json={
        "id": "offline-response", "model": "local-fixture", "object": "chat.completion",
        "created": 0, "usage": usage,
        "choices": [{
            "index": 0, "finish_reason": finish,
            "message": {
                "role": "assistant", "content": None,
                "reasoning_content": "provider-private",
                "tool_calls": [{"id": "offline-call", "type": "function",
                                "function": {"name": "wait", "arguments": "{}"}}],
            },
        }],
    })


async def test_production_sdk_confirms_only_the_exact_serialized_input(monkeypatch):
    context = {
        "instance_handle": "i:reader", "events": [{"sequence": 4, "message": {"content": "note"}}],
        "workbench": {"material_refs": ["record@1"]},
    }
    trace = Trace()
    calls = []

    async def receive(request):
        payload = json.loads(request.content)
        calls.append(payload)
        assert json.loads(payload["messages"][-1]["content"]) == context
        assert payload["tools"] == WAIT
        assert payload["model"] == "local-fixture"
        assert payload["max_tokens"] == 460
        assert KEY not in request.content.decode()
        return completion(request, usage={"completion_tokens": 3, "prompt_tokens": 40,
                                           "total_tokens": 43})

    install_transport(monkeypatch, receive)
    model, definition = assemble(trace, provider_input_token_count=lambda messages, tools: 40)
    message, finish, usage, events, refs = await model.invoke(definition, context, WAIT, 500)
    assert len(calls) == 1 and message["tool_calls"][0]["id"] == "offline-call"
    assert set(message) == {"role", "tool_calls"} and "provider-private" not in str(message)
    assert (finish, usage, events, refs) == ("tool_calls", 43, (4,), ("record@1",))
    [(sent, request), (kind, data)] = trace.events
    assert sent == "provider_request" and request["wire_sha256"] == data["wire_sha256"]
    assert request["request_bytes"] > request["message_content_bytes"] > 0
    assert data["prompt_tokens"] == 40
    assert kind == "provider_response" and len(data["wire_sha256"]) == 64
    assert KEY not in str(trace.events)


async def test_changed_wire_is_blocked_before_transport_and_never_confirms(monkeypatch):
    trace = Trace()

    async def should_not_send(request):
        pytest.fail("mutated serialized input reached provider transport")

    async def alter(request):
        payload = json.loads(request.content)
        payload["messages"][-1]["content"] = "{}"
        request._content = json.dumps(payload).encode()

    install_transport(monkeypatch, should_not_send, alter=alter)
    model, definition = assemble(trace)
    with pytest.raises(ModelCallFailed, match="SDK_WIRE_CONTENT_CHANGED"):
        await model.invoke(definition, {"events": [{"sequence": 7}]}, WAIT, 500)
    assert not trace.events


async def test_late_authority_revocation_blocks_matching_wire_before_transport(monkeypatch):
    trace = Trace()
    real_context = {"instance_handle": "i:reader", "workbench": {"material_refs": ["record@1"]}}
    checked = []

    async def should_not_send(request):
        pytest.fail("revoked material reached provider transport")

    def validate(context):
        checked.append(context)
        raise PermissionDenied("private policy detail")

    install_transport(monkeypatch, should_not_send)
    model, definition = assemble(trace, validate_input=validate)
    with pytest.raises(ModelCallFailed, match="^MODEL_WIRE_AUTHORITY_CHANGED$") as rejected:
        await model.invoke(definition, real_context, WAIT, 500)
    assert rejected.value.code == "MODEL_WIRE_AUTHORITY_CHANGED"
    assert rejected.value.stage == "BEFORE_DISPATCH"
    assert checked == [real_context]
    assert not trace.events


async def test_provider_failure_has_one_call_and_does_not_confirm_or_leak(monkeypatch):
    trace = Trace()
    calls = 0

    async def unavailable(request):
        nonlocal calls
        calls += 1
        return httpx.Response(503, json={"error": {"message": "private credentials"}})

    install_transport(monkeypatch, unavailable)
    model, definition = assemble(trace)
    with pytest.raises(RuntimeError, match="^PROVIDER_ERROR$"):
        await model.invoke(definition, {"events": [{"sequence": 8}]}, WAIT, 500)
    assert calls == 1
    assert [kind for kind, _ in trace.events] == ["provider_request", "provider_failure"]
    assert trace.events[0][1]["wire_sha256"] == trace.events[1][1]["wire_sha256"]
    assert "acknowledged_feedback" not in str(trace.events)
    assert "private credentials" not in str(trace.events)


@pytest.mark.parametrize("bound,bytes_limit,code", [
    (499, None, "COST_BOUND_UNAVAILABLE"), (500, 1, "LLM_INPUT_LIMIT"),
])
async def test_provider_limits_reject_before_transport(monkeypatch, bound, bytes_limit, code):
    async def should_not_send(request):
        pytest.fail("request over an explicit limit reached provider transport")

    trace = Trace()
    install_transport(monkeypatch, should_not_send)
    model, definition = assemble(trace, max_input_bytes=bytes_limit)
    with pytest.raises(ModelCallFailed, match=code) as rejected:
        await model.invoke(definition, {}, WAIT, bound)
    assert (rejected.value.code, rejected.value.stage) == (code, "BEFORE_DISPATCH")
    assert not trace.events


@pytest.mark.parametrize("duplicate_keys", [False, True])
async def test_intake_native_proposal_rejects_ambiguous_fields_and_keeps_usage(
    monkeypatch, duplicate_keys,
):
    trace = Trace()

    async def receive(request):
        native = json.loads(request.content)
        assert len(native["tools"]) == 1
        assert native["tools"][0]["function"]["name"] == "interpret_task"
        assert native["messages"][0]["content"] == "Interpretation only."
        args = '{"seed_hints":["EXAMPLE"]'
        if duplicate_keys:
            args += ',"seed_hints":[]'
        return httpx.Response(200, json={
            "id": "response", "model": "local-fixture", "object": "chat.completion",
            "created": 0, "usage": {"completion_tokens": 5, "prompt_tokens": 10,
                                     "total_tokens": 15},
            "choices": [{
                "index": 0, "finish_reason": "tool_calls",
                "message": {"role": "assistant", "tool_calls": [{
                    "id": "proposal", "type": "function",
                    "function": {"name": "interpret_task", "arguments": args + "}"},
                }]},
            }],
        })

    install_transport(monkeypatch, receive)
    model, _ = assemble(trace)
    proposal, tokens = await model.invoke_proposal(
        "diagnosis.scoping", "Interpretation only.", {}, TaskInterpretationProposal,
        max_tokens=500,
    )
    assert tokens == 15
    if duplicate_keys:
        assert proposal is None
    else:
        assert proposal is not None and proposal.seed_hints == ("EXAMPLE",)
