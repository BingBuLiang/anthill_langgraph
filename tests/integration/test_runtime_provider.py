"""Exercise the production Provider over real SDK serialization without any network."""

import json
from pathlib import Path

import httpx
import openai
import pytest

from anthill.agents.registry import AgentRoleRegistry
from anthill.agents.scoping.merge import TaskInterpretationProposal
from anthill.contracts.errors import PermissionDenied
from anthill.host.exceptions import ModelCallFailed
from anthill.host.tools import native_actions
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
    options.setdefault("provider_input_token_count", lambda messages, tools: 40)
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


async def test_supported_report_review_is_wire_only(monkeypatch):
    events = [
        {"sequence": 1, "message": {"primitive": "REPORT", "verdict": "SUPPORTED", "hypothesis": "H1@1"}},
        {"sequence": 2, "message": {"primitive": "REPORT", "verdict": "REFUTED"}},
        {"sequence": 3, "message": {"primitive": "REPORT", "verdict": "UNDETERMINED"}},
        {"sequence": 4, "message": {"primitive": "REPORT", "reason": "topology"}},
        {"sequence": 5, "message": {"primitive": "INFORM"}},
        {"sequence": 6, "message": {"primitive": "REPORT", "verdict": "SUPPORTED", "hypothesis": "H2@1"}},
    ]
    context = {"instance_handle": "A2", "capability": ROLE, "events": events, "projection": {}}
    validated = []
    sent = []

    async def receive(request):
        messages = json.loads(request.content)["messages"]
        assert messages[-1]["role"] == "user"
        sent.append(json.loads(messages[-1]["content"])["events"])
        return completion(request)

    install_transport(monkeypatch, receive)
    model, definition = assemble(Trace(), validate_input=validated.append)
    _, _, _, receipts, _ = await model.invoke(definition, context, WAIT, 500)
    review = sent[0][1]
    assert review["type"] == "DIAGNOSTIC_REVIEW"
    assert "当前故障机制依赖的前提是否本身存在异常？" in review["message"]
    assert sent[0] == [events[0], review, *events[1:], review]
    assert validated == [context]
    assert receipts == (1, 2, 3, 4, 5, 6)
    for other in ({**context, "events": []}, {**context, "capability": "diagnosis.verifier"}):
        await model.invoke(definition, other, WAIT, 500)
        assert sent[-1] == other["events"]


async def test_production_sdk_confirms_only_the_exact_serialized_input(monkeypatch):
    context = {
        "instance_handle": "i:reader", "events": [{"sequence": 4, "message": {"content": "note"}}],
        "projection": {"material_refs": ["record@1"]},
    }
    trace = Trace()
    calls = []

    async def receive(request):
        payload = json.loads(request.content)
        calls.append(payload)
        assert json.loads(payload["messages"][-1]["content"]) == context
        assert payload["tools"] == WAIT
        assert payload["tool_choice"] == "auto"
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


@pytest.mark.parametrize(("provider_message", "normalized"), [
    ({"content": "Nothing else is needed now."}, {"content": "Nothing else is needed now."}),
    ({"content": "", "tool_calls": []}, {"content": ""}),
    ({"content": None, "tool_calls": None}, {}),
    ({}, {}),
])
async def test_completed_no_action_response_keeps_prose_usage_and_actual_ack(
    monkeypatch, provider_message, normalized,
):
    trace = Trace()
    context = {"instance_handle": "i:reader", "events": [{"sequence": 7}],
               "projection": {"material_refs": ["record@1"]}}
    attempts = []

    async def receive(request):
        wire = json.loads(request.content)
        attempts.append(wire)
        assert wire["tool_choice"] == "auto"
        assert json.loads(wire["messages"][-1]["content"]) == context
        return httpx.Response(200, json={
            "id": "stop-response", "model": "local-fixture", "object": "chat.completion",
            "created": 0, "usage": {"prompt_tokens": 10, "completion_tokens": 4,
                                     "total_tokens": 14},
            "choices": [{"index": 0, "finish_reason": "stop", "message": {
                "role": "assistant", "reasoning_content": "provider-private", **provider_message,
            }}],
        })

    install_transport(monkeypatch, receive)
    model, definition = assemble(trace)
    message, finish, usage, events, refs = await model.invoke(definition, context, WAIT, 500)
    assert message == {"role": "assistant", "tool_calls": [], **normalized}
    assert (finish, usage, events, refs) == ("stop", 14, (7,), ("record@1",))
    assert len(attempts) == 1
    assert [kind for kind, _ in trace.events] == ["provider_request", "provider_response"]
    assert trace.events[0][1]["wire_sha256"] == trace.events[1][1]["wire_sha256"]
    assert trace.events[1][1]["usage_tokens"] == 14
    assert "provider-private" not in str(trace.events)


@pytest.mark.parametrize(("finish", "wire_message", "expected"), [
    ("length", {"content": "Partial text"}, {"content": "Partial text"}),
    ("stop", {"function_call": {"name": "wait", "arguments": "{}"}}, {"function_call": None}),
    ("stop", {"refusal": "private provider refusal"}, {"refusal": None}),
])
async def test_incomplete_or_unsupported_sdk_shapes_are_not_erased(
    monkeypatch, finish, wire_message, expected,
):
    async def receive(request):
        return httpx.Response(200, json={
            "id": "provider-result", "model": "local-fixture", "object": "chat.completion",
            "created": 0, "choices": [{"index": 0, "finish_reason": finish, "message": {
                "role": "assistant", **wire_message,
            }}],
        })

    install_transport(monkeypatch, receive)
    model, definition = assemble(Trace())
    message, actual_finish, *_ = await model.invoke(definition, {}, WAIT, 500)
    assert actual_finish == finish
    assert message == {"role": "assistant", **({"tool_calls": []} if finish == "stop" else {}),
                       **expected}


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
    real_context = {"instance_handle": "i:reader", "projection": {"material_refs": ["record@1"]}}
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


async def test_intake_prose_is_not_a_structured_proposal_but_usage_is_kept(monkeypatch):
    async def receive(request):
        assert json.loads(request.content)["tool_choice"] == "required"
        return httpx.Response(200, json={
            "id": "intake-prose", "model": "local-fixture", "object": "chat.completion",
            "created": 0, "usage": {"completion_tokens": 5, "prompt_tokens": 10,
                                     "total_tokens": 15},
            "choices": [{"index": 0, "finish_reason": "stop", "message": {
                "role": "assistant", "content": "I found no new source.",
            }}],
        })

    install_transport(monkeypatch, receive)
    model, _ = assemble(Trace())
    assert await model.invoke_proposal(
        "diagnosis.scoping", "Interpretation only.", {}, TaskInterpretationProposal,
        max_tokens=500,
    ) == (None, 15)


@pytest.mark.parametrize("duplicate_keys", [False, True])
async def test_intake_native_proposal_rejects_ambiguous_fields_and_keeps_usage(
    monkeypatch, duplicate_keys,
):
    trace = Trace()

    async def receive(request):
        native = json.loads(request.content)
        assert len(native["tools"]) == 1
        assert native["tool_choice"] == "required"
        tool = native["tools"][0]["function"]
        assert tool["name"] == "interpret_task"
        schema = TaskInterpretationProposal.model_json_schema()
        assert tool["description"] == schema["description"]
        assert "description" not in tool["parameters"]
        for name, field in tool["parameters"]["properties"].items():
            assert field["description"] == schema["properties"][name]["description"]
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


def archived_response(stamp):
    path = Path(__file__).parents[1] / "fixtures" / f"q1_20261215_{stamp}_response.json"
    return json.loads(path.read_bytes())["body"]


async def replay_response(monkeypatch, body):
    async def receive(request):
        return httpx.Response(200, json=body)

    install_transport(monkeypatch, receive)
    model, definition = assemble(Trace())
    tools = [
        {"type": "function", "function": {"name": name, "parameters": {"type": "object"}}}
        for name in ("load_skill", "list_commands")
    ]
    return await model.invoke(definition, {}, tools, 500)


@pytest.mark.parametrize("stamp", ["195407", "200206"])
async def test_archived_q1_empty_placeholders_keep_native_batch(monkeypatch, stamp):
    body = archived_response(stamp)
    original = body["choices"][0]["message"]
    message, finish, usage, *_ = await replay_response(monkeypatch, body)
    calls = native_actions(message, finish)
    assert calls == original["tool_calls"]
    assert [call["function"]["name"] for call in calls] == ["load_skill", "list_commands"]
    assert message["content"] == original["content"]
    assert usage == body["usage"]["total_tokens"]


@pytest.mark.parametrize(("key", "value"), [
    ("refusal", " "),
    ("function_call", {"name": "wait", "arguments": ""}),
    ("function_call", {"name": "", "arguments": "{}"}),
    ("audio", {"id": "", "data": "AA==", "expires_at": 0, "transcript": ""}),
    ("audio", {"id": "", "data": "", "expires_at": 1, "transcript": ""}),
    ("audio", {"id": "", "data": "", "expires_at": 0, "transcript": "private"}),
    ("audio", {"id": "", "data": "", "expires_at": 0, "transcript": "", "extra": "x"}),
])
async def test_unsupported_output_still_rejects_entire_batch(monkeypatch, key, value):
    body = archived_response("195407")
    body["choices"][0]["message"][key] = value
    message, finish, *_ = await replay_response(monkeypatch, body)
    assert message[key] is None
    with pytest.raises(ModelCallFailed) as error:
        native_actions(message, finish)
    assert error.value.code == "INVALID_TOOL_ENVELOPE"


@pytest.mark.parametrize(("finish", "code"), [
    ("length", "INCOMPLETE_RESPONSE"),
    ("tool_calls", "INVALID_TOOL_CALL_ID"),
])
async def test_placeholders_do_not_mask_truncation_or_duplicate_ids(monkeypatch, finish, code):
    body = archived_response("200206")
    choice = body["choices"][0]
    choice["finish_reason"] = finish
    if finish == "tool_calls":
        first, second = choice["message"]["tool_calls"]
        second["id"] = first["id"]
    message, actual_finish, *_ = await replay_response(monkeypatch, body)
    with pytest.raises(ModelCallFailed) as error:
        native_actions(message, actual_finish)
    assert error.value.code == code


@pytest.mark.parametrize("refusal", ["", "cannot comply"])
async def test_intake_accepts_only_empty_gateway_placeholders(monkeypatch, refusal):
    body = archived_response("195407")
    wire = body["choices"][0]["message"]
    wire["refusal"] = refusal
    wire["tool_calls"] = [{
        "id": "proposal", "type": "function",
        "function": {"name": "interpret_task", "arguments": '{"seed_hints":["EXAMPLE"]}'},
    }]

    async def receive(request):
        return httpx.Response(200, json=body)

    install_transport(monkeypatch, receive)
    model, _ = assemble(Trace())
    proposal, usage = await model.invoke_proposal(
        "diagnosis.scoping", "Interpretation only.", {}, TaskInterpretationProposal, max_tokens=500,
    )
    assert usage == body["usage"]["total_tokens"]
    if refusal:
        assert proposal is None
    else:
        assert proposal is not None and proposal.seed_hints == ("EXAMPLE",)


async def test_empty_placeholders_do_not_create_actions_on_stop(monkeypatch):
    body = archived_response("200206")
    choice = body["choices"][0]
    choice["finish_reason"] = "stop"
    choice["message"]["tool_calls"] = None
    message, finish, *_ = await replay_response(monkeypatch, body)
    assert native_actions(message, finish) == []
    assert message["content"] == choice["message"]["content"]


@pytest.mark.parametrize("tamper", [False, True])
async def test_short_topology_ids_confirm_only_the_bound_wire(monkeypatch, tamper):
    from anthill.context.projection import model_input

    edge = "topology:edge:e1@" + "a" * 64
    node = "topology:node:core%3Aeth0@" + "b" * 64
    context = {
        "instance_handle": "i:reader",
        "events": [{"sequence": 7, "message": {"references": [edge], "targets": [node]}}],
        "projection": {
            "material_refs": [edge, node, "E1"],
            "evidence_bodies": [{"text": edge}],
        },
    }
    validated = []

    async def alter(request):
        payload = json.loads(request.content)
        visible = json.loads(payload["messages"][-1]["content"])
        visible["events"][0]["message"]["references"] = ["e2"]
        payload["messages"][-1]["content"] = json.dumps(visible, ensure_ascii=False)
        request._content = json.dumps(payload).encode()

    async def receive(request):
        assert not tamper
        visible = json.loads(json.loads(request.content)["messages"][-1]["content"])
        assert visible["events"][0]["message"] == {"references": ["e1"], "targets": ["core:eth0"]}
        projection = visible["projection"]
        assert projection["material_refs"] == ["e1", "core:eth0", "E1"]
        assert projection["evidence_bodies"][0]["text"] == edge
        return completion(request)

    install_transport(monkeypatch, receive, alter=alter if tamper else None)
    model, definition = assemble(Trace(), validate_input=validated.append)
    visible = model_input(context)
    if tamper:
        with pytest.raises(ModelCallFailed, match="SDK_WIRE_CONTENT_CHANGED"):
            await model.invoke(definition, visible, WAIT, 500)
        assert not validated
    else:
        *_, events, refs = await model.invoke(definition, visible, WAIT, 500)
        assert validated == [visible] and context["projection"]["material_refs"] == [edge, node, "E1"]
        assert events == (7,) and refs == ("e1", "core:eth0", "E1")
