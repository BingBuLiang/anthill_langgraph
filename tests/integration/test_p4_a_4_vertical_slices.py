"""Direct diagnosis resource and Evidence admission vertical slices."""

import pytest
from test_p4_a_1_vertical_slices import DirectRouteModel, IndependentRouteModel, _app

from anthill.case.commands import StartDiagnosisCommand
from anthill.case.records import CaseStatus
from anthill.host.resources import BudgetResource


@pytest.mark.asyncio
async def test_independent_review_reuses_direct_evidence(tmp_path):
    model = IndependentRouteModel()
    app, _ = _app(tmp_path, model)
    result = await app.start(StartDiagnosisCommand(
        case_id="case:a4-direct", scenario_id="scenario:a4-direct", question="Does CE have the route?",
        requested_read_devices=("CE", "ISP"),
    ))
    assert result.status is CaseStatus.COMPLETED
    assert model.calls == 6
    assert result.diagnosis_result.evidence_ids == (model.evidence_id,)
    [report] = [row["payload"] for row in result.diagnosis_trace if row["kind"] == "verification_report"]
    assert report["conclusion"] == "SUPPORTED" and report["report_ref"]
    assert not any(row["kind"] == "verification_read" for row in result.diagnosis_trace)


@pytest.mark.asyncio
async def test_exhausted_read_budget_cannot_produce_a_conclusion(tmp_path):
    model = DirectRouteModel()
    app, _ = _app(tmp_path, model, quota_overrides={BudgetResource.NETWORK_READ: 0})
    result = await app.start(StartDiagnosisCommand(
        case_id="case:a4-quota", scenario_id="scenario:a4-quota", question="Does CE have the route?",
        requested_read_devices=("CE", "ISP"),
    ))
    assert result.status is CaseStatus.ABSTAINED
    assert result.diagnostic_decision == "abstain"
    assert model.evidence_id is None
    assert "NETWORK_READ_BUDGET_EXHAUSTED" in str(result.diagnosis_trace)
    assert not any(row["kind"] == "verification_report" for row in result.diagnosis_trace)
