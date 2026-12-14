"""Safety and wire compatibility of the shared native communication parser."""

import json

import pytest

from anthill.host.exceptions import ModelCallFailed
from anthill.host.native_tools import communication_tools, native_action, native_actions


def call(name, arguments, call_id="call-1"):
    return {"id": call_id, "type": "function", "function": {
        "name": name, "arguments": arguments,
    }}


@pytest.mark.parametrize("name", [
    "verify", "verify_formal", "request_discovery", "respond", "reassess",
    "submit_reasoning_update", "update_question_dispositions", "record_lead", "record_unknown",
])
def test_retired_role_tools_cannot_be_called(name):
    names = {tool["function"]["name"] for tool in communication_tools()}
    assert name not in names
    with pytest.raises(ModelCallFailed) as rejected:
        native_action(call(name, "{}"), {})
    assert rejected.value.code == "TOOL_NOT_EXPOSED"


@pytest.mark.parametrize(("action", "required"), [
    ("request", ("receiver", "content")),
    ("report", ("request_id",)),
    ("inform", ("receiver", "content")),
    ("handoff", ("receiver", "content")),
])
def test_native_primitive_exposes_content_refs_and_only_the_required_address(action, required):
    schema = next(item["function"]["parameters"] for item in communication_tools()
                  if item["function"]["name"] == action)
    assert set(schema["required"]) == set(required)
    expected = {"request_id", "reviews", "content", "references"} if action == "report" else {*required, "references"}
    if action == "request":
        expected.add("targets")
    assert set(schema["properties"]) == expected
    assert not schema["additionalProperties"]


@pytest.mark.parametrize("forged", ["authorization_ref", "sender", "case_id", "request_id"])
def test_request_cannot_forge_the_runtime_authority(forged):
    secret = "fixture-private-information"
    args = {"receiver": "worker", "content": "Review record.", forged: secret}
    with pytest.raises(ValueError, match="^INVALID_ACTION$") as rejected:
        native_action(call("request", json.dumps(args)), {})
    assert secret not in str(rejected.value)


@pytest.mark.parametrize("arguments", [
    '{"content":"fixture-secret","content":"another argument"}',
    '{"content":"fixture-secret",}',
    '{"content":NaN}',
    '["fixture-secret"]',
    '{"content":"fixture-secret"',
])
def test_invalid_json_cannot_execute_or_leak_arguments(arguments):
    with pytest.raises(ModelCallFailed) as rejected:
        native_action(call("report", arguments), {})
    assert "fixture-secret" not in str(rejected.value)
    assert "fixture-secret" not in json.dumps(rejected.value.detail)


def test_native_batch_accepts_distinct_ids_but_never_a_duplicate_or_truncated_batch():
    request = call("request", '{"receiver":"worker","content":"Check the record."}')
    pause = call("wait", "{}", call_id="call-2")
    reply = {"role": "assistant", "tool_calls": [request, pause]}
    assert native_actions(reply, "tool_calls") == [request, pause]
    with pytest.raises(ModelCallFailed, match="No complete action batch"):
        native_actions(reply, "length")
    with pytest.raises(ModelCallFailed, match="require unique"):
        native_actions({**reply, "tool_calls": [request, request]}, "tool_calls")


@pytest.mark.parametrize("args", [
    {"content": "Unbound."},
    {"content": "Blank.", "request_id": " "},
    {"content": "Forged.", "request_id": "r:one", "receiver": "worker"},
])
def test_report_needs_a_single_request_identity_and_never_selects_a_receiver(args):
    with pytest.raises(ValueError, match="INVALID_ACTION"):
        native_action(call("report", json.dumps(args)), {})
