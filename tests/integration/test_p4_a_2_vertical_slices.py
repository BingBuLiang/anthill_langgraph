"""Exercise direct Evidence decisions and diagnosis read policy end to end."""

from typing import Any, cast

import pytest
from test_p4_a_1_vertical_slices import DirectRouteModel, IndependentRouteModel, _app

from anthill.case.commands import CaseRunResult, StartDiagnosisCommand
from anthill.case.records import CaseStatus
from anthill.host.resources import BudgetResource

OSPF_COMMAND = "show ip ospf interface json"
CE_MTU = "The CE interface eth0 reports MTU 1500."


def cli(device="CE", command=OSPF_COMMAND):
    return {"device": device, "command": command, "purpose": "Measure the local OSPF interface MTU"}


def event_rows(result: CaseRunResult, kind: str) -> list[dict[str, Any]]:
    return [
        cast(dict[str, Any], event["payload"])
        for event in result.diagnosis_trace if event["kind"] == kind
    ]


@pytest.mark.asyncio
async def test_structured_route_evidence_closes_case_after_independent_review(tmp_path):
    model = IndependentRouteModel()
    app, store = _app(tmp_path, model)
    result = await app.start(StartDiagnosisCommand(
        case_id="case:p4a2", scenario_id="scenario:p4a2", question="Does CE have the route?",
        requested_read_devices=("CE", "ISP"),
    ))
    assert result.status is CaseStatus.COMPLETED, result.diagnosis_trace[-8:]
    assert result.diagnosis_result.evidence_ids == (model.evidence_id,)
    assert "diagnosis.verifier" in model.roles
    [read] = event_rows(result, "diagnosis_read")
    assert model.evidence_id in read["evidence_refs"]
    with store.transaction(write=False) as tx:
        assert tx.get(result.case_id).diagnosis_result == result.diagnosis_result
        _, budget = tx.budget(result.case_id, "VERIFICATION")
        assert budget.used[BudgetResource.NETWORK_READ] == 1
        assert not budget.reservations


@pytest.mark.asyncio
async def test_invalid_evidence_cannot_close_case(tmp_path):
    model = DirectRouteModel(invalid=True)
    app, store = _app(tmp_path, model)
    result = await app.start(StartDiagnosisCommand(
        case_id="case:p4a2", scenario_id="scenario:p4a2", question="Does CE have the route?",
        requested_read_devices=("CE", "ISP"),
    ))
    assert result.status is CaseStatus.ABSTAINED
    assert result.diagnostic_decision == "abstain"
    assert any(row.get("admission_issue", {}).get("code") == "EVIDENCE_NOT_FOUND"
               for row in event_rows(result, "diagnosis_turn_rejected"))
    assert "diagnosis.verifier" not in model.roles
    with store.transaction(write=False) as tx:
        assert tx.get(result.case_id).diagnosis_result == result.diagnosis_result


@pytest.mark.asyncio
async def test_duplicate_direct_cli_read_reuses_existing_observation(tmp_path):
    class Model:
        calls = 0

        async def propose(self, role, instructions, payload, schema):
            if role == "diagnosis.scoping":
                return schema.model_validate({"goal": {"symptoms": [{
                    "symptom_id": "sym-1", "description": CE_MTU, "object_hints": ["CE"],
                }]}})
            raise AssertionError(role)

        async def propose_tools(self, role, instructions, messages, tools):
            from native_tool_fixture import native_action, native_feedback
            assert role == "diagnosis.general"
            self.calls += 1
            if self.calls == 1:
                return native_action({"kind": "READ_CLI", "request": cli()})
            if self.calls == 2:
                return native_action({"kind": "READ_CLI", "request": cli()})
            feedback = native_feedback(messages)
            if self.calls == 3:
                assert feedback["reused"] is True
                return native_action({"kind": "READ_CLI", "request": cli()})
            assert feedback["code"] == "DIAGNOSIS_READ_ALREADY_OBSERVED"
            assert feedback["issue"]["existing_observation_id"]
            return native_action({"kind": "ABSTAIN", "reason": "Already observed."})

    model = Model()
    app, store = _app(tmp_path, model, quota_overrides={BudgetResource.NETWORK_READ: 2})
    result = await app.start(StartDiagnosisCommand(
        case_id="case:p4a2", scenario_id="scenario:p4a2", question=CE_MTU,
        requested_read_devices=("CE", "ISP"),
    ))
    assert result.status is CaseStatus.ABSTAINED, result.rendered_answer
    assert len(event_rows(result, "diagnosis_read")) == 1
    assert event_rows(result, "diagnosis_read_reused")
    with store.transaction(write=False) as tx:
        assert len(tx.observations(result.case_id)) == 1
        _, budget = tx.budget(result.case_id, "VERIFICATION")
        assert budget.used[BudgetResource.NETWORK_READ] == 1
        assert not budget.reservations


@pytest.mark.asyncio
async def test_case_denied_cli_cannot_be_read_by_diagnosis(tmp_path):
    from anthill.host.policy import HostPolicy

    class Model:
        calls = 0
        roles = []

        async def propose(self, role, instructions, payload, schema):
            self.roles.append(role)
            if role == "diagnosis.scoping":
                return schema.model_validate({"goal": {"symptoms": [{
                    "symptom_id": "sym-1", "description": CE_MTU, "object_hints": ["CE"],
                }]}})
            raise AssertionError(role)

        async def propose_tools(self, role, instructions, messages, tools):
            from native_tool_fixture import native_action, native_feedback
            self.roles.append(role)
            assert role == "diagnosis.general"
            self.calls += 1
            if self.calls == 1:
                return native_action({"kind": "READ_CLI", "request": cli()})
            assert native_feedback(messages)["code"] == "READ_NOT_AUTHORIZED"
            return native_action({"kind": "ABSTAIN", "reason": "CLI denied."})

    model = Model()
    app, store = _app(tmp_path, model, host_policy=HostPolicy(
        readable_devices={"CE", "ISP"}, allowed_operations={"READ_BGP_ROUTE"},
        denied_operations={"READ_CLI"},
    ))
    result = await app.start(StartDiagnosisCommand(
        case_id="case:p4a2", scenario_id="scenario:p4a2", question=CE_MTU,
        requested_read_devices=("CE", "ISP"),
    ))
    assert result.status is CaseStatus.ABSTAINED, result.rendered_answer
    assert "diagnosis.verifier" not in model.roles
    with store.transaction(write=False) as tx:
        assert not tx.observations(result.case_id)
