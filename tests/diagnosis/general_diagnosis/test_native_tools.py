import json

import pytest

from anthill.diagnosis.agents.exceptions import ModelCallFailed
from anthill.diagnosis.general_diagnosis.native_tools import (
    diagnosis_native_action,
    diagnosis_native_tools,
)


def call(name, args):
    return {"role": "assistant", "tool_calls": [{"id": "call-1", "type": "function", "function": {
        "name": name, "arguments": json.dumps(args),
    }}]}


def test_native_reasoning_delta_combines_declarations():
    tools = diagnosis_native_tools({})
    proposal = diagnosis_native_action(call("submit_reasoning_update", {
        "hypotheses": [{"ref": "local:h1", "mechanism": "m", "rationale": "r"}],
        "questions": [{"ref": "local:q", "question": "Why?", "hypothesis_refs": ["local:h1"]}],
    }), tools)
    assert proposal.hypotheses[0].ref == "local:h1"
    assert proposal.questions[0].hypothesis_refs == ("local:h1",)
    with pytest.raises(ModelCallFailed) as empty:
        diagnosis_native_action(call("submit_reasoning_update", {"hypotheses": []}), tools)
    assert empty.value.detail[0]["error_type"] == "empty_reasoning_update"
    for retired in ("update_hypotheses", "update_interpretations", "update_critical_unknowns",
                    "update_question_dispositions", "reassess"):
        with pytest.raises(ModelCallFailed, match="unavailable"):
            diagnosis_native_action(call(retired, {}), tools)


def test_semantic_schema_appears_only_in_its_update_tool():
    tools = diagnosis_native_tools({})
    update = next(t["function"] for t in tools if t["function"]["name"] == "submit_reasoning_update")
    rationale = update["parameters"]["$defs"]["HypothesisUpdate"]["properties"]["rationale"]
    assert "Required" in rationale["description"] and "omit" in rationale["description"].lower()
    assert "local:<name>" in update["description"]
    verify = next(t["function"] for t in tools if t["function"]["name"] == "verify_open")
    assert "in-depth investigation" in verify["description"]
    for tool in tools:
        function = tool["function"]
        properties = function["parameters"]["properties"]
        assert ("hypotheses" in properties) == (
            function["name"] in {"submit_reasoning_update", "propose_hypotheses"}
        )
        assert ("relations" in properties) == (function["name"] == "submit_claims")
    propose = next(t["function"]["parameters"] for t in tools
                   if t["function"]["name"] == "propose_hypotheses")
    assert set(propose["$defs"]["ProposeHypothesis"]["required"]) == {"mechanism", "rationale"}
    assert not {"status", "supports", "questions"} & propose["$defs"]["ProposeHypothesis"]["properties"].keys()


def test_exposure_and_single_action_are_enforced():
    tools = diagnosis_native_tools({"final_turn": True})
    assert {item["function"]["name"] for item in tools} == {
        "conclude", "abstain",
    }
    with pytest.raises(ModelCallFailed, match="unavailable"):
        diagnosis_native_action(call("reassess", {}), tools)
    with pytest.raises(ModelCallFailed, match="unavailable"):
        diagnosis_native_action(call("submit_reasoning_update", {
            "hypotheses": [{"ref": "h", "mechanism": "m", "rationale": "r"}],
        }), tools)
    message = call("abstain", {"reason": "unknown"})
    second = call("abstain", {"reason": "another decision"})["tool_calls"][0]
    second["id"] = "call-2"
    message["tool_calls"].append(second)
    with pytest.raises(ModelCallFailed) as exc:
        diagnosis_native_action(message, tools)
    assert exc.value.detail[0]["error_type"] == "SINGLE_ACTION_REQUIRED"
    assert "Choose one diagnosis tool" in exc.value.detail[0]["message"]


def test_cli_is_not_exposed_to_gda_but_legacy_contract_remains_valid():
    from anthill.diagnosis.general_diagnosis.supervisor import DiagnosisProposal

    tools = diagnosis_native_tools({})
    names = {item["function"]["name"] for item in tools}
    assert "read_network" in names
    assert "read_cli" not in names
    with pytest.raises(ModelCallFailed, match="unavailable"):
        diagnosis_native_action(call("read_cli", {}), tools)
    legacy = DiagnosisProposal.model_validate({"action": {"kind": "READ_CLI", "request": {
        "device": "CE", "command": "show version", "purpose": "inspect device",
    }}})
    assert legacy.action.kind == "READ_CLI"


def test_read_gate_hides_physical_read_tool_only():
    tools = diagnosis_native_tools({"decision_input": {"action_availability": {
        "network_read_unavailable_reason": "GDA_READS_AWAIT_FIRST_HANDOFF",
    }}})
    names = {item["function"]["name"] for item in tools}
    assert not {"read_network", "read_cli"} & names
    assert {"inspect_evidence", "load_skill", "delegate_scoping", "verify_open",
            "submit_reasoning_update"} <= names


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
    ("abstain", {}, "reason", "missing", "required"),
    ("submit_reasoning_update", {"hypotheses": [{"ref": "H", "mechanism": "x" * 601}]},
     "hypotheses[0].mechanism", "string_too_long", "600"),
    ("revise_scope", {"base_revision": -1, "rationale": "test"},
     "<extra>", "extra_forbidden", "Remove undeclared"),
    ("submit_reasoning_update", {"hypotheses": [{"ref": "x", "fault_targets": ["a", "a"]}]},
     "hypotheses[0].fault_targets", "diagnosis_unique_fault_targets", "unique"),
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
        diagnosis_native_action(call("abstain", {"reason": secret, secret: secret}), diagnosis_native_tools({}))
    assert exc.value.detail[0]["field_path"] == "<extra>"
    assert secret not in str(exc.value)
    assert secret not in json.dumps(exc.value.detail)


async def test_validation_failure_reaches_retry_without_input_values():
    from anthill.diagnosis.general_diagnosis.supervisor import GeneralDiagnosisAgent

    conversations = []
    secret = "PRIVATE_SECRET_123"

    class Pack:
        finding_summary = ()
        case_id = "case:test"
        available_capabilities = ()

        def model_dump(self, **kwargs):
            return {}

    class Model:
        async def propose_tools(self, role, instructions, messages, tools):
            conversations.append(messages)
            if len(conversations) == 1:
                return call("submit_reasoning_update", {
                    "hypotheses": [{"ref": "H", "mechanism": secret * 100}],
                    secret: secret,
                })
            return call("abstain", {"reason": "Blocked"})

    async def dispatch(action):
        raise AssertionError("unexpected dispatch")

    result = await GeneralDiagnosisAgent(Model(), max_turns=3).run(
        context_pack=Pack, verify_hypothesis=dispatch, revise_scope=dispatch,
        review_turn=lambda *args: None, required_stop=lambda: None,
    )
    assert result.code == "ABSTAIN"
    correction = json.loads(conversations[1][-1]["content"])["admission_correction"]
    assert {item["error_type"] for item in correction["detail"]} == {
        "extra_forbidden", "string_too_long",
    }
    receipt = json.loads(conversations[1][2]["content"])
    assert receipt["detail"] == correction["detail"]
    assert secret not in json.dumps(correction)
    assert secret not in json.dumps(receipt)


async def test_multiple_actions_send_safe_correction_to_next_turn():
    from anthill.diagnosis.general_diagnosis.supervisor import GeneralDiagnosisAgent

    conversations = []

    class Pack:
        finding_summary = ()
        case_id = "case:test"
        available_capabilities = ()

        def model_dump(self, **kwargs):
            return {}

    class Model:
        async def propose_tools(self, role, instructions, messages, tools):
            conversations.append(messages)
            if len(conversations) == 1:
                message = call("abstain", {"reason": "private input"})
                second = call("abstain", {"reason": "another decision"})["tool_calls"][0]
                second["id"] = "call-2"
                message["tool_calls"].append(second)
                return message
            return call("abstain", {"reason": "Blocked"})

    async def dispatch(action):
        raise AssertionError("unexpected dispatch")

    result = await GeneralDiagnosisAgent(Model(), max_turns=3).run(
        context_pack=Pack, verify_hypothesis=dispatch, revise_scope=dispatch,
        review_turn=lambda *args: None, required_stop=lambda: None,
    )
    assert result.code == "ABSTAIN"
    payload = json.loads(conversations[1][-1]["content"])
    detail = payload["admission_correction"]["detail"][0]
    assert detail["error_type"] == "SINGLE_ACTION_REQUIRED"
    assert "one terminal decision" in detail["message"]
    assert "private input" not in json.dumps(detail)
    for receipt in conversations[1][2:4]:
        assert json.loads(receipt["content"])["detail"][0] == detail


async def test_native_turn_uses_host_admission_before_dispatch():
    from anthill.diagnosis.general_diagnosis.supervisor import GeneralDiagnosisAgent

    reviewed = []
    dispatched = []
    payloads = []
    conversations = []

    class Pack:
        finding_summary = ()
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
                    "verify_open",
                    {
                        "goal": {"mode": "premise", "question": "Is it reachable?"},
                        "targets": [{"device": "CE"}],
                    },
                )
            return call("abstain", {"reason": "Blocked"})

    def review(turn, revision, stop_code):
        reviewed.append(turn.kind)
        if revision == 0:
            return {"code": "DENIED", "reason": "Not authorized"}
        return None

    async def dispatch(action):
        dispatched.append(action)

    result = await GeneralDiagnosisAgent(Model(), max_turns=3).run(
        context_pack=Pack, verify_hypothesis=dispatch, revise_scope=dispatch,
        review_turn=review, required_stop=lambda: None,
    )
    assert result.code == "ABSTAIN"
    assert reviewed == ["VERIFY_OPEN", "ABSTAIN"]
    assert dispatched == []
    assert payloads[1]["admission_feedback"]["code"] == "DENIED"
    assert conversations[1][1]["role"] == "assistant"
    receipt = conversations[1][2]
    assert receipt["tool_call_id"] == "call-1"
    assert json.loads(receipt["content"])["status"] == "rejected"
