"""P04 wire regressions through the production Case, SDK and SQLite."""

import json

import pytest
from test_runtime_p01 import SCOPING, completion, events, run_case, tools_reply
from gda_fixtures import material_index, sdk_feedback

pytestmark = pytest.mark.usefixtures("named_reasoning_refs")

def raw_call(name, arguments):
    return completion(calls=[{
        "id": "p04-call", "type": "function",
        "function": {"name": name, "arguments": arguments},
    }])



@pytest.mark.parametrize(("value", "code"), [
    ('{"k":1,"k":2}', "duplicate_json_key"),
    ('{"k":{"x":1,"x":2,}}', "duplicate_json_key"),
    ('{"k":NaN}', "json_invalid"),
    ('{"k":1e999}', "json_invalid"),
    ('{"k": [1,,]}', "json_invalid"),
    ('{"k": [1,]', "json_invalid"),
    ('{"required":,}', "json_invalid"),
    ('[]', "ARGUMENT_OBJECT_REQUIRED"),
])
def test_unrecoverable_native_arguments(value, code):
    from native_tool_fixture import native_call

    from anthill.diagnosis.agents.exceptions import ModelCallFailed
    from anthill.diagnosis.agents.native_tools import tool_arguments

    [call] = native_call("evaluate", value)["tool_calls"]
    with pytest.raises(ModelCallFailed) as failure:
        tool_arguments(call, {"evaluate"})
    assert failure.value.code == code


@pytest.mark.parametrize("plain_text", [True, False])
async def test_terminal_choice_preserves_budget_and_missing_e_gate(tmp_path, monkeypatch, plain_text):
    from anthill.contracts.enums import BudgetResource, CaseStatus

    sent = []
    reasons = "".join(
        f"Candidate {n} still requires independent corroboration at the configured observation scope. "
        for n in range(16)
    ).strip()

    def provider(request):
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        sent.append(wire)
        if plain_text:
            return completion(content="The investigation remains incomplete.")
        return tools_reply("abstain", {"reason": reasons})

    result, _ = await run_case(
        tmp_path, monkeypatch, provider,
        base_url="https://api.openai.com/v1", quotas={BudgetResource.LLM_CALL: 2},
    )
    assert result.status == (CaseStatus.STOPPED if plain_text else CaseStatus.ABSTAINED)
    [wire] = sent
    assert wire["tool_choice"] == "required" and wire["parallel_tool_calls"] is False
    assert [row["function"]["name"] for row in wire["tools"]] == ["respond"]
    [stop] = events(result, "diagnosis_stopped")
    if plain_text:
        assert stop["interaction_error"] == "TOOL_CALL_REQUIRED"
        assert stop["stop_code"] == "LLM_CALL_BUDGET_EXHAUSTED"
    else:
        assert stop["interaction_error"] is None
        assert stop["reason"] == reasons
    assert stop["verification_budget_used"]["LLM_CALL"] == 2
    assert result.diagnostic_decision == (None if plain_text else "abstain")


async def test_known_bgp_view_limit_blocks_another_physical_read(tmp_path, monkeypatch):
    general = 0
    read = {
        "device": "CE", "operation": "READ_BGP_ROUTE",
        "scope": {"vrf": "default", "afi_safi": "ipv4", "table": "adj_rib_in_pre_policy"},
        "args": {"peer": "192.0.2.6", "prefix": "10.10.10.0/24"},
        "purpose": "Determine whether the local router receives the prefix.",
    }

    def provider(request):
        nonlocal general
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        general += 1
        payload = json.loads(wire["messages"][-1]["content"])
        if general == 1:
            return tools_reply("read_network", read)
        if general == 2:
            [view] = payload["context_pack"]["authorized_investigation"]["network_view_capabilities"]
            assert view["device"] == "CE" and view["peer"] == "192.0.2.6"
            assert view["status"] == "UNSUPPORTED"
            return tools_reply("read_network", {
                **read, "refresh_reason": "Repeat the unavailable view once.",
            })
        assert "BGP_PRE_POLICY_VIEW_UNAVAILABLE" in payload["admission_feedback"]["reason"]
        return tools_reply("abstain", {"reason": "The pre-policy view requires unavailable capability."})

    result, store = await run_case(
        tmp_path, monkeypatch, provider,
        bgp_peer={"warning": "Inbound soft reconfiguration not enabled"},
    )
    assert general == 3, result.rendered_answer
    with store.transaction(write=False) as tx:
        [observation] = tx.observations(result.case_id)
    assert observation.normalization_error == "BGP_PRE_POLICY_VIEW_UNAVAILABLE"

