import json

import pytest

from anthill.diagnosis.agents.exceptions import ModelCallFailed
from anthill.diagnosis.general_diagnosis.native_tools import (
    diagnosis_native_proposal,
    diagnosis_native_tools,
)


def call(name, args):
    return {"role": "assistant", "tool_calls": [{"id": "call-1", "type": "function", "function": {
        "name": name, "arguments": json.dumps(args),
    }}]}


def test_native_updates_are_independent_actions():
    tools = diagnosis_native_tools({})
    proposal = diagnosis_native_proposal(call("update_hypotheses", {
        "hypotheses": [{"ref": "h1", "mechanism": "m", "rationale": "r"}],
    }), tools)
    assert proposal.action.kind == "UPDATE_HYPOTHESES"
    assert proposal.hypotheses[0].ref == "h1"
    unknown = diagnosis_native_proposal(call("update_critical_unknowns", {
        "critical_unknowns": [{"ref": "q", "question": "Why?", "hypothesis_refs": ["h1"]}],
    }), tools)
    assert unknown.action.kind == "UPDATE_CRITICAL_UNKNOWNS"
    with pytest.raises(ModelCallFailed, match="non-empty"):
        diagnosis_native_proposal(call("update_hypotheses", {"hypotheses": []}), tools)
    with pytest.raises(ModelCallFailed, match="unavailable"):
        diagnosis_native_proposal(call("update_diagnosis", {}), tools)


def test_semantic_schema_appears_only_in_its_update_tool():
    tools = diagnosis_native_tools({})
    update = next(t["function"] for t in tools if t["function"]["name"] == "update_hypotheses")
    rationale = update["parameters"]["$defs"]["HypothesisUpdate"]["properties"]["rationale"]
    assert "Required" in rationale["description"] and "omit" in rationale["description"]
    assert "same-batch" in update["description"]
    assert "independently" in update["description"]
    verify = next(t["function"] for t in tools if t["function"]["name"] == "verify_open")
    assert "in-depth investigation" in verify["description"]
    for tool in tools:
        function = tool["function"]
        properties = function["parameters"]["properties"]
        assert ("hypotheses" in properties) == (function["name"] == "update_hypotheses")


def test_exposure_and_single_action_are_enforced():
    tools = diagnosis_native_tools({"final_turn": True})
    assert {item["function"]["name"] for item in tools} == {
        "conclude", "abstain",
    }
    with pytest.raises(ModelCallFailed, match="unavailable"):
        diagnosis_native_proposal(call("reassess", {}), tools)
    with pytest.raises(ModelCallFailed, match="unavailable"):
        diagnosis_native_proposal(call("update_hypotheses", {
            "hypotheses": [{"ref": "h", "mechanism": "m", "rationale": "r"}],
        }), tools)
    message = call("abstain", {"reason": "unknown"})
    second = call("conclude", {})["tool_calls"][0]
    second["id"] = "call-2"
    message["tool_calls"].append(second)
    with pytest.raises(ModelCallFailed, match="exactly one"):
        diagnosis_native_proposal(message, tools)


def test_read_gate_hides_both_physical_read_tools_only():
    tools = diagnosis_native_tools({"decision_input": {"action_availability": {
        "network_read_unavailable_reason": "GDA_READS_AWAIT_FIRST_HANDOFF",
    }}})
    names = {item["function"]["name"] for item in tools}
    assert not {"read_network", "read_cli"} & names
    assert {"inspect_evidence", "load_skill", "delegate_scoping", "verify_open",
            "update_hypotheses"} <= names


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
                return call("verify_open", {
                    "question": "Is it reachable?", "targets": [{"device": "CE"}],
                })
            return call("abstain", {"reason": "Blocked"})

    def review(turn, revision, stop_code):
        reviewed.append(turn.action.kind)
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
