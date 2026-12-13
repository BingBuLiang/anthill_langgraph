import json

import pytest

from anthill.agents.registry import AgentRoleRegistry
from anthill.host.session import RoleSession
from anthill.host.exceptions import ModelCallFailed
from anthill.agents.general_diagnosis.native_tools import (
    diagnosis_native_action,
    diagnosis_native_actions,
    diagnosis_native_tools,
)


def call(name, args):
    return {"role": "assistant", "tool_calls": [{"id": "call-1", "type": "function", "function": {
        "name": name, "arguments": json.dumps(args),
    }}]}


def current_native_feedback(messages):
    assert messages[-1]["role"] == "user"
    index = max(i for i, row in enumerate(messages[:-1]) if row["role"] == "assistant")
    proposal = messages[index]
    feedback = messages[index + 1:-1]
    assert all(row["role"] == "tool" for row in feedback)
    assert [row["tool_call_id"] for row in feedback] == [row["id"] for row in proposal["tool_calls"]]
    return proposal, feedback


def test_retired_writes_are_rejected_by_the_native_parser():
    tools = diagnosis_native_tools({})
    for retired in ("claim", "submit_reasoning_update", "update_hypotheses", "update_interpretations",
                    "update_critical_unknowns", "update_question_dispositions", "reassess"):
        with pytest.raises(ModelCallFailed) as failure:
            diagnosis_native_action(call(retired, {}), tools)
        assert failure.value.detail[0]["error_type"] == "TOOL_NOT_EXPOSED"


def test_semantic_schema_appears_only_in_its_update_tool():
    tools = {item["function"]["name"]: item["function"]["parameters"]
             for item in diagnosis_native_tools({})}
    assert set(tools["verify"]["required"]) == {"question", "rationale", "target_hypotheses"}
    assert "goal" not in tools["verify"]["properties"]
    assert "target_hypotheses" in tools["verify"]["properties"]
    candidate = tools["hypothesize"]["$defs"]["Candidate"]
    assert set(candidate["required"]) == {"mechanism", "rationale", "fault_targets"}
    assert not {"ref", "status", "supports", "questions"} & candidate["properties"].keys()
    assert "claim" not in tools
    assert set(tools["relate"]["properties"]) == {"relations"}


def test_exposure_and_single_action_are_enforced():
    tools = diagnosis_native_tools({"final_turn": True})
    assert {item["function"]["name"] for item in tools} == {
        "respond",
    }
    with pytest.raises(ModelCallFailed, match="unavailable"):
        diagnosis_native_action(call("reassess", {}), tools)
    with pytest.raises(ModelCallFailed, match="unavailable"):
        diagnosis_native_action(call("submit_reasoning_update", {
            "hypotheses": [{"ref": "h", "mechanism": "m", "rationale": "r"}],
        }), tools)
    message = call("respond", {"decision": "abstain", "summary": "unknown"})
    second = call("respond", {"decision": "abstain", "summary": "another decision"})["tool_calls"][0]
    second["id"] = "call-2"
    message["tool_calls"].append(second)
    with pytest.raises(ModelCallFailed) as exc:
        diagnosis_native_action(message, tools)
    assert exc.value.detail[0]["error_type"] == "SINGLE_ACTION_REQUIRED"
    assert "terminal decision alone" in exc.value.detail[0]["message"]


def test_observe_has_only_available_read_variants():
    tools = diagnosis_native_tools({"context_pack": {"task_constraints": {
        "allowed_operations": ["READ_IP_ROUTE"],
    }}})
    observe = next(item["function"] for item in tools if item["function"]["name"] == "observe")
    assert "operation" in observe["parameters"]["required"]
    assert "command" not in observe["parameters"]["properties"]
    with pytest.raises(ModelCallFailed, match="unavailable"):
        diagnosis_native_action(call("read_cli", {}), tools)


def test_unavailable_network_budget_hides_physical_read_tool_only():
    tools = diagnosis_native_tools({"context_pack": {"action_availability": {
        "network_read_unavailable_reason": "NETWORK_READ_BUDGET_EXHAUSTED",
    }}})
    names = {item["function"]["name"] for item in tools}
    assert "observe" not in names
    assert {"look", "learn", "request_discovery", "verify",
            "hypothesize", "revise", "relate"} <= names
    assert "claim" not in names


def test_wire_schemas_have_resolvable_references():
    tools = diagnosis_native_tools({})
    for tool in tools:
        schema = tool["function"]["parameters"]
        def visit(value, schema=schema):
            if isinstance(value, dict):
                if "$ref" in value:
                    assert value["$ref"].split("/")[-1] in schema["$defs"]
                for child in value.values():
                    visit(child)
            elif isinstance(value, list):
                for child in value:
                    visit(child)
        visit(schema)


@pytest.mark.parametrize(("name", "args", "path", "error_type", "constraint"), [
    ("respond", {"decision": "abstain"}, "summary", "missing", "required"),
    ("hypothesize", {"hypotheses": [{"ref": "H", "mechanism": "x" * 1601, "rationale": "test"}]},
     "hypotheses[0].mechanism", "string_too_long", "1600"),
    ("request_scope", {"base_revision": -1, "rationale": "test"},
     "<extra>", "extra_forbidden", "Remove undeclared"),
    ("hypothesize", {"hypotheses": [{"mechanism": "m", "rationale": "r", "fault_targets": ["a"] * 11}]},
     "hypotheses[0].fault_targets", "too_long", "10"),
])
def test_validation_feedback_is_specific_and_safe(name, args, path, error_type, constraint):
    with pytest.raises(ModelCallFailed) as exc:
        diagnosis_native_action(call(name, args), diagnosis_native_tools({}))
    detail = next(item for item in exc.value.detail if item["error_type"] == error_type)
    assert detail["field_path"] == path
    assert constraint in detail["message"]
    assert exc.value.stage == "TOOL_ARGUMENT_VALIDATION"
    assert exc.value.retryable


def test_validation_feedback_never_includes_unknown_keys_or_input_values():
    secret = "API_KEY_PRIVATE_123"
    with pytest.raises(ModelCallFailed) as exc:
        diagnosis_native_action(call("respond", {"decision": "abstain", "summary": secret, secret: secret}), diagnosis_native_tools({}))
    assert exc.value.detail[0]["field_path"] == "<extra>"
    assert secret not in str(exc.value)
    assert secret not in json.dumps(exc.value.detail)


async def test_validation_failure_reaches_retry_without_input_values():
    from anthill.agents.general_diagnosis.supervisor import GeneralDiagnosisAgent

    conversations = []
    secret = "PRIVATE_SECRET_123"

    class Pack:
        case_id = "case:test"
        available_capabilities = ()

        def model_dump(self, **kwargs):
            return {}

    class Model:
        async def propose_tools(self, role, instructions, messages, tools):
            conversations.append(messages)
            if len(conversations) == 1:
                return call("hypothesize", {
                    "hypotheses": [{"ref": "H", "mechanism": secret * 200, "rationale": "Test"}],
                    secret: secret,
                })
            return call("respond", {"decision": "abstain", "summary": "Blocked"})

    async def dispatch(action):
        raise AssertionError("unexpected dispatch")

    result = await GeneralDiagnosisAgent(
        Model(), roles=AgentRoleRegistry.from_package(), max_turns=3,
    ).run(
        role_session=RoleSession(),
        context_pack=Pack, verify_hypothesis=dispatch, revise_scope=dispatch,
        review_native_action=lambda *args: None, required_stop=lambda: None,
    )
    assert result.code == "ABSTAIN"
    correction = json.loads(conversations[1][-1]["content"])["admission_correction"]
    assert {item["error_type"] for item in correction["detail"]} == {
        "extra_forbidden", "string_too_long", "missing", "too_short",
    }
    _, [receipt_message] = current_native_feedback(conversations[1])
    receipt = json.loads(receipt_message["content"])
    assert receipt["detail"] == correction["detail"]
    assert secret not in json.dumps(correction)
    assert secret not in json.dumps(receipt)


async def test_multiple_actions_send_safe_correction_to_next_turn():
    from anthill.agents.general_diagnosis.supervisor import GeneralDiagnosisAgent

    conversations = []

    class Pack:
        case_id = "case:test"
        available_capabilities = ()

        def model_dump(self, **kwargs):
            return {}

    class Model:
        async def propose_tools(self, role, instructions, messages, tools):
            conversations.append(messages)
            if len(conversations) == 1:
                message = call("respond", {"decision": "abstain", "summary": "private input"})
                second = call("respond", {"decision": "abstain", "summary": "another decision"})["tool_calls"][0]
                second["id"] = "call-2"
                message["tool_calls"].append(second)
                return message
            return call("respond", {"decision": "abstain", "summary": "Blocked"})

    async def dispatch(action):
        raise AssertionError("unexpected dispatch")

    result = await GeneralDiagnosisAgent(
        Model(), roles=AgentRoleRegistry.from_package(), max_turns=3,
    ).run(
        role_session=RoleSession(),
        context_pack=Pack, verify_hypothesis=dispatch, revise_scope=dispatch,
        review_native_action=lambda *args: None, required_stop=lambda: None,
    )
    assert result.code == "ABSTAIN"
    payload = json.loads(conversations[1][-1]["content"])
    detail = payload["admission_correction"]["detail"][0]
    assert detail["error_type"] == "SINGLE_ACTION_REQUIRED"
    assert "terminal decision alone" in detail["message"]
    assert "private input" not in json.dumps(detail)
    _, receipts = current_native_feedback(conversations[1])
    assert len(receipts) == 2
    for receipt in receipts:
        assert json.loads(receipt["content"])["detail"][0] == detail


async def test_native_turn_uses_host_admission_before_dispatch():
    from anthill.agents.general_diagnosis.supervisor import GeneralDiagnosisAgent

    reviewed = []
    dispatched = []
    payloads = []
    conversations = []

    class Pack:
        case_id = "case:test"
        available_capabilities = ()

        def model_dump(self, **kwargs):
            return {}

    class Model:
        async def propose_tools(self, role, instructions, messages, tools):
            conversations.append(messages)
            payloads.append(json.loads(messages[-1]["content"]))
            if len(payloads) == 1:
                return call(
                    "verify",
                    {
                        "question": "Is it reachable?", "rationale": "Check the open condition.",
                        "focus_devices": ["CE"], "target_hypotheses": ["hyp:fixture@1"],
                    },
                )
            return call("respond", {"decision": "abstain", "summary": "Blocked"})

    def review(turn, revision, stop_code, tool_call):
        assert all(tool_call)
        reviewed.append(turn.kind)
        if revision == 0:
            return {"code": "DENIED", "reason": "Not authorized"}
        return None

    async def dispatch(action):
        dispatched.append(action)

    result = await GeneralDiagnosisAgent(
        Model(), roles=AgentRoleRegistry.from_package(), max_turns=3,
    ).run(
        role_session=RoleSession(),
        context_pack=Pack, verify_hypothesis=dispatch, revise_scope=dispatch,
        review_native_action=review, required_stop=lambda: None,
    )
    assert result.code == "ABSTAIN"
    assert reviewed == ["VERIFY_OPEN", "ABSTAIN"]
    assert dispatched == []
    assert payloads[1]["admission_feedback"]["code"] == "DENIED"
    proposal, [receipt] = current_native_feedback(conversations[1])
    assert proposal["tool_calls"][0]["function"]["name"] == "verify"
    assert receipt["tool_call_id"] == "call-1"
    assert json.loads(receipt["content"])["status"] == "rejected"


def test_learn_and_look_are_an_independent_read_batch():
    tools = diagnosis_native_tools({})
    message = call("learn", {"query": "OSPF"})
    extra = call("look", {
        "request": {
            "operation": "search", "query": "bgp", "stream": "stdout",
            "observation_ids": ["obs:fixture"],
        },
    })["tool_calls"][0]
    extra["id"] = "call-2"
    message["tool_calls"].append(extra)
    actions = diagnosis_native_actions(
        message["tool_calls"], tools, first_action=True, allow_pool_queries=True,
    )
    assert None not in actions
    assert len(actions) == 2


def test_look_restore_stays_search_or_restore():
    tools = diagnosis_native_tools({})
    restore = diagnosis_native_action(call("look", {
        "request": {
            "operation": "restore", "observation_ids": ["obs:1"],
            "stream": "stdout", "byte_range": [0, 32],
        },
    }), tools)
    assert restore.request.root.operation == "restore"
