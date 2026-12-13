"""Skill requests in real diagnosis orchestration preserve network read capacity."""

import pytest
from gda_fixtures import material_index, validate_scripted_turn
from test_p4_a_1_vertical_slices import _app

from anthill.contracts.commands import StartDiagnosisCommand
from anthill.contracts.enums import CaseStatus


@pytest.mark.parametrize("load_stage", ["before_read", "after_read", "never"])
async def test_t17_t18_t20_gda_skill_optional_at_different_stages(tmp_path, load_stage):
    class Model:
        def __init__(self):
            self.general = []

        async def propose(self, role, instructions, payload, schema):
            if role == "diagnosis.scoping":
                return validate_scripted_turn(schema, payload, {"goal": {"symptoms": [{
                    "symptom_id": "s1", "description": "CE route is missing", "object_hints": ["CE"],
                }]}})
        async def propose_tools(self, role, instructions, messages, tools):
            from native_tool_fixture import native_call, native_payload
            payload = native_payload(messages)
            assert role == "diagnosis.general"
            self.general.append(payload)
            step = len(self.general)
            if (load_stage == "before_read" and step == 1) or (
                load_stage == "after_read" and step == 2
            ):
                action = {"kind": "LOAD_SKILL", "request": {
                    "skill_id": "diagnostic.ospf", "purpose": "Consult relevant guidance",
                }}
            elif step == (2 if load_stage == "before_read" else 1):
                action = {"kind": "READ_NETWORK", "request": {
                    "device": "CE", "operation": "READ_BGP_ROUTE",
                    "scope": {"vrf": "default", "afi_safi": "ipv4", "table": "loc_rib"},
                    "args": {"prefix": "10.10.10.0/24"}, "purpose": "Inspect route",
                }}
            else:
                action = {"kind": "ABSTAIN", "reason": "Further evidence needed"}
            return native_call(action.pop("kind").lower(), action.get("request", action))

    model = Model()
    app, _ = _app(tmp_path, model)
    result = await app.start(StartDiagnosisCommand(
        case_id="case:skill-budget", scenario_id="scenario:skill-budget",
        question="Does CE have the route?", requested_read_devices=("CE",),
    ))
    assert result.status is CaseStatus.ABSTAINED
    calls = model.general
    assert len(calls) == (2 if load_stage == "never" else 3)
    packs = [call["context_pack"] for call in calls]
    reads = [call["remaining_after_planned_dispatch"]["NETWORK_READ"] for call in calls]
    assert reads == ({"before_read": [6, 6, 5], "after_read": [6, 5, 5],
                      "never": [6, 5]}[load_stage])
    llm = [call["remaining_llm_calls"] for call in calls]
    assert all(a > b for a, b in zip(llm, llm[1:]))
    assert material_index(packs[-1])
    assert not packs[0].get("knowledge_slices")
    if load_stage == "never":
        assert not any(row["kind"] == "skill_loaded" for row in result.diagnosis_trace)
    else:
        loaded = packs[1 if load_stage == "before_read" else 2]
        assert loaded["skill_feedback"]["status"] == "LOADED"
        assert any(row["skill_id"] == "diagnostic.ospf" for row in loaded["knowledge_slices"])
