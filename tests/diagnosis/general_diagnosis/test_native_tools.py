"""Safety and wire compatibility of the shared native communication parser."""

import json

import pytest

from anthill.host.exceptions import ModelCallFailed
from anthill.communication.tools import communication_tools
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


@pytest.mark.parametrize("role", ["diagnosis.general", "diagnosis.verifier", "diagnosis.scoping"])
def test_role_specific_communication_models_and_parser(role):
    from anthill.communication.messages import ACTIONS, validate_action

    menu = {t["function"]["name"]: t["function"]["parameters"]
            for t in communication_tools(capability=role)}
    assert menu.keys() == (ACTIONS.keys() - {"cancel"}) | {"cancel_request"}
    assert ("targets" in menu["request"]["properties"]) == (role == "diagnosis.general")
    assert ("reviews" in menu["report"]["properties"]) == (role == "diagnosis.verifier")
    ordinary = {"request_id": "r:x", "content": "  Observed.  "}
    request = {"receiver": "diagnosis.verifier", "content": "Check the observed state."}
    for name, args in {
        "request": request, "report": ordinary, "inform": request, "handoff": request,
        "cancel_request": {"request_id": "r:x"}, "wait": {},
        "finish": {"content": "Adopt the finding.", "references": ["R1"]},
    }.items():
        schema = menu[name]
        wire = {"results": args["references"], "note": args["content"]} if name == "finish" else args
        assert schema["additionalProperties"] is False
        assert set(schema.get("required", [])) <= wire.keys()
        if name == "finish":
            with pytest.raises(ValueError, match="INVALID_ACTION"):
                native_action(call(name, json.dumps(args)), {}, capability=role)
        if name == "cancel_request":
            assert validate_action("cancel", args) == args
            with pytest.raises(ValueError):
                native_action(call("cancel", json.dumps(args)), {}, capability=role)
        assert all("description" in field for field in schema["properties"].values())
        assert native_action(call(name, json.dumps(wire)), {}, capability=role) == (name, args)
        for bad in [args | {"producer": "fake"}, *(
            args | {field: value} for field in args for value in [False, 1, None, {}, " "]
        )]:
            with pytest.raises(ValueError):
                validate_action("cancel" if name == "cancel_request" else name, bad)
    assigned = request | {"targets": ["hyp:H@1", "claim:C@2"]}
    formal = {"request_id": "r:x", "reviews": [{
        "target_ref": "hyp:H@1", "coverage": "FULL_MECHANISM", "verdict": "SUPPORTED",
        "references": ["claim:C@2"], "reason": "Observed. " * 200,
    }]}
    for name, args, allowed in [("request", assigned, "diagnosis.general"),
                                ("report", formal, "diagnosis.verifier")]:
        action = call(name, json.dumps(args))
        if role == allowed:
            assert native_action(action, {}, capability=role) == (name, args)
        else:
            with pytest.raises(ValueError, match="INVALID_ACTION"):
                native_action(action, {}, capability=role)


def test_two_closed_report_shapes_and_reference_constraints():
    from anthill.communication.messages import validate_action

    review = {"target_ref": "hyp:H@1", "coverage": "PARTIAL", "verdict": "UNDETERMINED",
              "references": [], "reason": "Unknown."}
    formal = {"request_id": "r:x", "reviews": [review]}
    assert validate_action("report", formal) == formal
    for bad in (
        {"request_id": "r:x"}, formal | {"content": "Duplicate."}, formal | {"references": []},
        formal | {"reviews": []}, formal | {"request_id": "a" * 401},
        *(formal | {"reviews": [review | patch]} for patch in [
            {"producer": "fake"}, {"reason": " \n "}, {"target_ref": " "},
            {"coverage": "FULL"}, {"verdict": "TRUE"}, {"references": [" "]},
            {"references": ["a" * 401]}, {"references": [1]}, {"reason": False},
        ]),
    ):
        with pytest.raises(ValueError):
            validate_action("report", bad)
    for refs in ([], ["m:report"], ["result:"], [1], None):
        with pytest.raises(ValueError):
            validate_action("finish", {"content": "Done.", "references": refs})
    for targets in (["hyp:H"], ["claim:C@0"], ["ev:E@1"], "claim:C@1", [None]):
        with pytest.raises(ValueError):
            validate_action("request", {"receiver": "worker", "content": "Check.", "targets": targets})
