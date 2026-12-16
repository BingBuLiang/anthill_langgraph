"""Safety and wire compatibility of the shared native communication parser."""

import json

import pytest

from anthill.host.exceptions import ModelCallFailed
from anthill.host.tools import action_tools
from anthill.host.tools import native_action, native_actions


def call(name, arguments, call_id="call-1"):
    return {"id": call_id, "type": "function", "function": {
        "name": name, "arguments": arguments,
    }}


@pytest.mark.parametrize("name", [
    "verify", "verify_formal", "request_discovery", "respond", "reassess",
    "submit_reasoning_update", "update_question_dispositions", "record_lead", "record_unknown",
])
def test_retired_role_tools_cannot_be_called(name):
    names = {tool["function"]["name"] for tool in action_tools()}
    assert name not in names
    with pytest.raises(ModelCallFailed) as rejected:
        native_action(call(name, "{}"), {})
    assert rejected.value.code == "TOOL_NOT_EXPOSED"


@pytest.mark.parametrize("name,fields,required", [
    ("request", "receiver hypothesis references targets instruction", "receiver"),
    ("report", "request_id references coverage verdict reason", "request_id"),
    ("inform", "receiver references note", "receiver"),
    ("handoff", "receiver references", "receiver references"),
    ("cancel_request", "request_id reason", "request_id"),
    ("wait", "", ""),
    ("finish_diagnosis", "results note", "results"),
])
def test_static_action_contract(name, fields, required):
    menu = {t["function"]["name"]: t["function"]["parameters"] for t in action_tools()}
    assert len(menu) == 7
    schema = menu[name]
    assert set(schema["properties"]) == set(fields.split())
    assert set(schema.get("required", [])) == set(required.split())
    assert schema["additionalProperties"] is False
    assert not {"if", "then", "else"} & schema.keys()
    with pytest.raises(ModelCallFailed):
        native_action(call(name, '{"sender":"forged"}'), {})


@pytest.mark.parametrize("forged", ["authorization_ref", "sender", "case_id", "request_id"])
def test_request_cannot_forge_the_runtime_authority(forged):
    secret = "fixture-private-information"
    args = {"receiver": "worker", "instruction": "Review record.", forged: secret}
    with pytest.raises(ValueError, match="^INVALID_ACTION$") as rejected:
        native_action(call("request", json.dumps(args)), {})
    assert secret not in str(rejected.value)
    assert secret not in json.dumps(rejected.value.detail)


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
    request = call("request", '{"receiver":"worker","instruction":"Check the record."}')
    pause = call("wait", "{}", call_id="call-2")
    reply = {"role": "assistant", "tool_calls": [request, pause]}
    assert native_actions(reply, "tool_calls") == [request, pause]
    with pytest.raises(ModelCallFailed, match="No complete action batch"):
        native_actions(reply, "length")
    with pytest.raises(ModelCallFailed, match="require unique"):
        native_actions({**reply, "tool_calls": [request, request]}, "tool_calls")


@pytest.mark.parametrize("args", [
    {"reason": "Unbound."},
    {"reason": "Blank.", "request_id": " "},
    {"reason": "Forged.", "request_id": "r:one", "receiver": "worker"},
])
def test_report_needs_a_single_request_identity_and_never_selects_a_receiver(args):
    with pytest.raises(ValueError, match="INVALID_ACTION"):
        native_action(call("report", json.dumps(args)), {})


@pytest.mark.parametrize("bad", [
    {"reviews": []}, {"target_ref": "H1"}, {"producer": "fake"}, {"reason": " "},
    {"coverage": "FULL"}, {"verdict": "TRUE"}, {"references": [" "]},
    {"references": [1]}, {"reason": False},
])
def test_report_rejects_extra_identity_and_invalid_values(bad):
    with pytest.raises(ModelCallFailed):
        native_action(call("report", json.dumps({"request_id": "Q1", **bad})), {})


def test_finish_uses_saved_results_only():
    for refs in ([], ["m:report"], ["result:"], [1], None):
        with pytest.raises(ModelCallFailed):
            native_action(call("finish_diagnosis", json.dumps({"results": refs})), {})
