"""Validate current SDK settings, transport failures, strict argument grammar and HVA wire schema."""

import json

import httpx
import pytest

from anthill.agents.registry import AgentRoleRegistry
from anthill.host.tools import action_tools
from anthill.evidence.observations import ContextEpochs
from anthill.host.exceptions import ModelCallFailed
from anthill.host.executor import runtime_hooks
from anthill.host.tools import native_action, native_actions
from anthill.infrastructure.agent_backends.structured_openai import OpenAIStructuredModel


from test_runtime_provider import KEY, WAIT, Trace, completion, install_transport


def parse_native(raw):
    return native_action({"function": {"name": "review", "arguments": raw}}, {"review": None})[1]


@pytest.mark.parametrize(("role", "base_url", "thinking", "on_wire"), [
    ("diagnosis.scoping", "https://api.deepseek.com", True, "enabled"),
    ("diagnosis.general", "https://api.deepseek.com/v1", True, "enabled"),
    ("diagnosis.verifier", "https://api.deepseek.com", True, "enabled"),
    ("diagnosis.scoping", "https://api.deepseek.com", False, "disabled"),
    ("diagnosis.general", "https://offline.invalid/v1", True, None),
])
async def test_structured_model_thinking_request(monkeypatch, role, base_url, thinking, on_wire):
    roles = AgentRoleRegistry.from_package()
    trace = Trace()
    requests = []
    model = OpenAIStructuredModel(
        trace, api_key=KEY, base_url=base_url, model="mock", roles=roles,
        context_limit_tokens=32768, deepseek_thinking=thinking, provider_input_token_count=lambda *_: 100,
    )

    async def mock(request):
        requests.append(json.loads(request.content))
        return completion(request)

    install_transport(monkeypatch, mock)
    context = {"instance_handle": "i:fixture", "events": [], "projection": {}}
    body, finish, _, _, _ = await model.invoke(roles.get(role), context, WAIT, 32768)
    [wire] = requests
    assert body["tool_calls"][0]["function"]["name"] == "wait"
    assert finish == "tool_calls" and "response_format" not in wire
    assert "reasoning_effort" not in wire
    assert wire["max_tokens"] == (16000 if on_wire == "enabled" else 6000)
    assert wire["tool_choice"] == "auto"  # A role may suspend without issuing a tool call.
    assert wire.get("thinking") == ({"type": on_wire} if on_wire else None)
    assert wire.get("temperature") == (None if on_wire == "enabled" else 0)


@pytest.mark.parametrize(("input_tokens", "expected"), [(100, 32000), (2000, 30768)])
async def test_output_budget_respects_context(monkeypatch, input_tokens, expected):
    roles = AgentRoleRegistry.from_package()
    model = OpenAIStructuredModel(
        Trace(), api_key=KEY, base_url="https://offline.invalid/v1", model="mock", roles=roles,
        context_limit_tokens=32768, max_output_tokens=32000, reasoning_effort="none",
        provider_input_token_count=lambda *_: input_tokens,
    )
    requests = []

    async def mock(request):
        requests.append(json.loads(request.content))
        return completion(request)

    install_transport(monkeypatch, mock)
    await model.invoke(roles.get("diagnosis.scoping"), {"instance_handle": "i:fixture"}, WAIT, 32768)
    [wire] = requests
    assert wire["max_tokens"] == expected
    assert wire["reasoning_effort"] == "none"
    assert "thinking" not in wire and wire["temperature"] == 0


async def test_transport_retry_is_metered_and_bounded(monkeypatch):
    roles = AgentRoleRegistry.from_package()
    trace = Trace()
    attempts = []

    async def timeout_response(request):
        attempts.append(request)
        raise httpx.ReadTimeout("Private transport content must never enter the trace.", request=request)

    install_transport(monkeypatch, timeout_response)
    backend = OpenAIStructuredModel(
        trace, api_key=KEY, base_url="https://offline.invalid/v1", model="mock",
        roles=roles, provider_input_token_count=lambda *_: 100, context_limit_tokens=1000,
    )
    with pytest.raises(RuntimeError, match="^PROVIDER_ERROR$"):
        await backend.invoke(roles.get("diagnosis.scoping"), {"instance_handle": "i:scoping"}, WAIT, 1000)
    assert len(attempts) == 1
    [(sent, audit), (kind, payload)] = trace.events
    assert sent == "provider_request" and audit["request_bytes"] == len(attempts[0].content)
    assert audit["wire_sha256"] == payload["wire_sha256"]
    assert "Private transport content" not in str(audit)
    assert kind == "provider_failure" and payload["actor"] == "i:scoping"
    assert "Private transport content" not in str(payload)


def test_strict_trailing_comma_rejects_mutation_and_preserves_legitimate_strings():
    legal = '{"text":"literal ,} and \\\" quote", "values":[1]}'
    assert parse_native(legal) == {"text": 'literal ,} and " quote', "values": [1]}
    for invalid in ('{"values":[1,]}', '{"values":[,]}', '{"values":[1,,]}'):
        with pytest.raises(ModelCallFailed, match="Invalid JSON"):
            parse_native(invalid)


def test_missing_object_comma_is_rejected_without_a_semantic_correction():
    with pytest.raises(ModelCallFailed, match="Invalid JSON"):
        parse_native('{"action":{"kind":"ABSTAIN" "reason":"Retain the literal ,} and exact value."}}')


@pytest.mark.parametrize("suffix", [' {"ignored":true}', ' trailing explanation', ' {broken'])
def test_extra_data_rejects_additional_intent(suffix):
    with pytest.raises(ModelCallFailed, match="Invalid JSON"):
        parse_native(' \n\t{"action":{"kind":"ABSTAIN","reason":"done"}}' + suffix)


@pytest.mark.parametrize("raw,code", [
    ('{"a":1,"a":2} trailing', "duplicate_json_key"),
    ('{"a":NaN} trailing', "json_invalid"),
    ('{"a": } trailing', "json_invalid"),
    ('\u00a0{"a":1} trailing', "json_invalid"),
])
def test_extra_data_recovery_keeps_existing_json_validation(raw, code):
    with pytest.raises(ModelCallFailed) as rejected:
        parse_native(raw)
    assert rejected.value.code == code


def test_literal_control_characters_require_valid_json_escape_sequences():
    invalid = '{"action":{"kind":"ABSTAIN","reason":"first\nsecond\tthird"}}'
    with pytest.raises(ModelCallFailed, match="Invalid JSON"):
        parse_native(invalid)
    assert parse_native(json.dumps({"reason": "first\nsecond\tthird"})) == {
        "reason": "first\nsecond\tthird",
    }


@pytest.mark.parametrize("raw", [
    '{"action":{"kind":"ABSTAIN"',
    '{"action":{"kind":"ABSTAIN" "kind":"CONCLUDE"}}',
    '{"action":{"kind":"ABSTAIN","reason":"an unescaped "quote" here"}}',
])
def test_json_repair_rejects_incomplete_or_ambiguous_values(raw):
    with pytest.raises(ModelCallFailed) as rejected:
        parse_native(raw)
    assert rejected.value.code == "json_invalid"


@pytest.mark.parametrize("status", ["SUPPORTED", "REFUTED", "PROVISIONAL", "UNDETERMINED"])
async def test_verifier_wire_schema_and_json_parser_use_the_same_four_states(monkeypatch, status):
    roles = AgentRoleRegistry.from_package()
    tools = runtime_hooks(
        roles=roles, read_gateway=None,  epochs=ContextEpochs(),
    )["tools"]
    declaration = next(t for t in action_tools()
                       if t["function"]["name"] == "report")
    definition = roles.get("diagnosis.verifier")
    trace = Trace()
    requests = []
    proposal = {
        "request_id": "m:request",
        "coverage": "PARTIAL", "verdict": status, "references": ["C1"],
        "reason": "The local proposition is independently examined.",
    }

    async def mock(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={
            "id": "completion", "object": "chat.completion", "created": 1, "model": "mock",
            "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
                "role": "assistant", "tool_calls": [{
                    "id": "one-review", "type": "function",
                    "function": {"name": "report", "arguments": json.dumps(proposal)},
                }],
            }}],
        })

    install_transport(monkeypatch, mock)
    model = OpenAIStructuredModel(
        trace, roles=roles, api_key=KEY, base_url="https://offline.invalid/v1",
        model="mock", provider_input_token_count=lambda *_: 100, context_limit_tokens=1000,
    )
    response, finish, _, _, _ = await model.invoke(
        definition, {"instance_handle": "i:verifier"}, [declaration], 1000,
    )
    [call] = native_actions(response, finish)
    _, parsed = native_action(call, tools)
    assert parsed["request_id"] == proposal["request_id"]
    assert parsed["verdict"] == status
    [wire] = requests
    [schema] = [item["function"]["parameters"] for item in wire["tools"]]
    assert set(schema["properties"]) == {"request_id", "references", "reason", "coverage", "verdict"}
    assert schema["required"] == ["request_id"]
    assert schema["additionalProperties"] is False
    assert set(schema["properties"]["verdict"]["anyOf"][0]["enum"]) == {
        "SUPPORTED", "REFUTED", "PROVISIONAL", "UNDETERMINED",
    }
    assert "response_format" not in wire
