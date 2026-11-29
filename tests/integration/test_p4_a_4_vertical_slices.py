"""Direct diagnosis resource and Evidence admission vertical slices."""

import pytest
from test_p4_a_1_vertical_slices import DirectRouteModel, _app

from anthill.contracts.commands import StartDiagnosisCommand
from anthill.contracts.enums import BudgetResource, CaseStatus


@pytest.mark.asyncio
async def test_direct_evidence_suffices_without_another_model_call(tmp_path):
    model = DirectRouteModel()
    app, _ = _app(tmp_path, model)
    result = await app.start(StartDiagnosisCommand(
        case_id="case:a4-direct", scenario_id="scenario:a4-direct", question="Does CE have the route?",
        requested_read_devices=("CE", "ISP"),
    ))
    assert result.status is CaseStatus.COMPLETED
    assert model.calls == 2
    assert result.diagnosis_result.evidence_ids == (model.evidence_id,)
    assert not any(row["kind"].startswith("verification_") for row in result.diagnosis_trace)


@pytest.mark.asyncio
async def test_exhausted_read_budget_cannot_produce_a_conclusion(tmp_path):
    model = DirectRouteModel()
    app, _ = _app(tmp_path, model, quota_overrides={BudgetResource.NETWORK_READ: 0})
    result = await app.start(StartDiagnosisCommand(
        case_id="case:a4-quota", scenario_id="scenario:a4-quota", question="Does CE have the route?",
        requested_read_devices=("CE", "ISP"),
    ))
    assert result.status is CaseStatus.ABSTAINED
    assert result.diagnosis_result is None
    assert model.evidence_id is None
    assert "NETWORK_READ_BUDGET_EXHAUSTED" in str(result.diagnosis_trace)
    assert not any(row["kind"] == "verification_report" for row in result.diagnosis_trace)
