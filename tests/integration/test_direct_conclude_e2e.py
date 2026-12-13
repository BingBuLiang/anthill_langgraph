"""Direct Evidence admission, independent review and optional Skills."""

import pytest
from native_tool_fixture import native_call
from test_p4_a_1_vertical_slices import DirectRouteModel, IndependentRouteModel, _app
from test_p4_a_2_vertical_slices import event_rows

from anthill.case.orchestration.context_projector import DiagnosisContextProjector
from anthill.contracts.commands import StartDiagnosisCommand
from anthill.contracts.diagnosis import AlternativeJudgment, DecisionBasis, FaultAnchor
from anthill.contracts.enums import CaseStatus


def test_conclusion_schema_uses_evidence_references():
    for model in (FaultAnchor, DecisionBasis, AlternativeJudgment):
        assert "finding_refs" not in model.model_json_schema()["properties"]
    schema = FaultAnchor.model_json_schema()
    assert "localization" in schema["required"]
    assert "subject_key" not in schema["properties"]


async def test_raw_cli_evidence_can_close_after_independent_review(tmp_path):
    class CliRoute(IndependentRouteModel):
        prefix = "Full"

        def general_action(self, payload):
            if self.calls == 1:
                return native_call("read_cli", {"request": {
                    "device": "CE", "command": "show ip ospf neighbor json",
                    "purpose": "Inspect the assigned adjacency.",
                }})
            if self.calls == 3:
                return native_call("propose_hypotheses", {"hypotheses": [{
                    "mechanism": "The adjacency is established on CE.",
                    "rationale": "Check the reported adjacency state.",
                    "fault_targets": ["CE"],
                }]})
            if self.calls == 4:
                [ref] = payload["committed_hypothesis_refs"]
                return native_call("verify_open", {"goal": {"mode": "full_mechanism", "hypothesis": ref},
                                                   "targets": [{"device": "CE"}]})
            return super().general_action(payload)

    model = CliRoute()
    app, store = _app(tmp_path, model)
    result = await app.start(StartDiagnosisCommand(
        case_id="case:raw-direct", scenario_id="scenario:direct", question="Does CE have an OSPF adjacency?",
        requested_read_devices=("CE", "ISP"),
    ))
    assert result.status is CaseStatus.COMPLETED, result.diagnosis_trace[-8:]
    assert result.diagnosis_result.evidence_ids == (model.evidence_id,)
    assert "diagnosis.verifier" in model.roles
    with store.transaction(write=False) as tx:
        [evidence] = tx.evidence(result.case_id)
        assert evidence.fact["kind"] == "raw_cli"
        assert tx.get(result.case_id).diagnosis_result == result.diagnosis_result


@pytest.mark.parametrize("fault", ["self_refutation", "incorrect_config_source"])
async def test_invalid_conclusion_has_specific_feedback(tmp_path, fault):
    class InvalidConclusion(DirectRouteModel):
        def general_action(self, payload):
            if self.calls == 4:
                decision = self.conclusion(payload)
                [ref] = decision["selected_hypotheses"]
                if fault == "self_refutation":
                    decision["alternatives"] = [{"hypothesis_ref": ref, "disposition": "REFUTED",
                                                  "rationale": "The evidence contradicts the mechanism.",
                                                  "evidence_refs": [self.evidence_id]}]
                else:
                    decision["anchors"][0]["kind"] = "CONFIGURATION"
                return native_call("conclude", decision)
            return super().general_action(payload)

    app, _ = _app(tmp_path, InvalidConclusion())
    result = await app.start(StartDiagnosisCommand(
        case_id="case:invalid-anchor", scenario_id="scenario:direct", question="Does CE have the route?",
        requested_read_devices=("CE", "ISP"),
    ))
    assert result.status is CaseStatus.ABSTAINED
    assert result.diagnostic_decision == "abstain"
    [rejection] = event_rows(result, "diagnosis_turn_rejected")
    assert (
        "SELECTED_HYPOTHESIS_IS_ALTERNATIVE" if fault == "self_refutation"
        else "CONFIGURATION_ANCHOR_WRONG_SOURCE"
    ) in {error["code"] for error in rejection["admission_issue"]["errors"]}


@pytest.mark.parametrize("mode", ["unloaded", "delivered", "cropped"])
async def test_vrrp_checklist_is_loaded_on_request(tmp_path, monkeypatch, mode):
    load_skill = mode != "unloaded"
    if mode == "cropped":
        model_input = DiagnosisContextProjector.model_input

        def without_skill_body(self, context):
            payload = model_input(self, context)
            payload.pop("knowledge_slices", None)
            return payload

        monkeypatch.setattr(DiagnosisContextProjector, "model_input", without_skill_body)

    class VrrpModel:
        def __init__(self):
            self.calls = 0

        async def propose(self, role, instructions, payload, schema):
            if role == "diagnosis.scoping":
                return schema.model_validate({})
            raise AssertionError(role)

        async def propose_tools(self, role, instructions, messages, tools):
            from native_tool_fixture import native_action, native_payload
            payload = native_payload(messages)
            self.calls += 1
            pack = payload["context_pack"]
            if self.calls == 1:
                assert not pack.get("knowledge_slices")
                assert any(row["skill_id"] == "diagnostic.vrrp" and not row.get("loaded_sections")
                           for row in pack["skill_catalog"])
                if load_skill:
                    return native_action({"kind": "LOAD_SKILL", "request": {
                        "skill_id": "diagnostic.vrrp", "purpose": "Understand VRRP before investigation",
                    }})
            else:
                assert load_skill and self.calls == 2
                assert pack["skill_feedback"]["status"] == "LOADED"
                if mode == "cropped":
                    assert not pack.get("knowledge_slices")
                else:
                    [skill] = pack["knowledge_slices"]
                    assert skill["skill_id"] == "diagnostic.vrrp"
                    assert "real interface address" in skill["content"]
            return native_action({
                "kind": "ABSTAIN", "reason": "Peer observations have not been collected.",
            })

    model = VrrpModel()
    app, _ = _app(tmp_path, model)
    result = await app.start(StartDiagnosisCommand(
        case_id="case:vrrp-checklist", scenario_id="scenario:vrrp",
        question="CE and ISP report VRRP dual-master.",
        requested_read_devices=("CE", "ISP"),
    ))
    assert result.status is CaseStatus.ABSTAINED, result.rendered_answer
    assert model.calls == (2 if load_skill else 1)
    deliveries = event_rows(result, "diagnosis_knowledge_delivered")
    vrrp_refs = [ref for delivery in deliveries for ref in delivery["knowledge_refs"]
                 if ref.startswith("diagnostic.vrrp:SKILL@")]
    assert bool(vrrp_refs) is (mode == "delivered")
