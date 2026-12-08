"""Diagnosis recovery and authorization using direct evidence conclusions."""

import pytest
from native_tool_fixture import native_call
from test_p4_a_1_vertical_slices import IndependentRouteModel, _app
from test_p4_a_2_vertical_slices import event_rows

from anthill.case.diagnosis_trace import recover_diagnosis_trace
from anthill.case.policies.resolution import HostPolicy
from anthill.contracts.commands import StartDiagnosisCommand
from anthill.contracts.enums import CaseStatus


class RecoveryModel(IndependentRouteModel):
    def __init__(self, *, always_invalid=False, unauthorized=False):
        super().__init__()
        self.always_invalid = always_invalid
        self.unauthorized = unauthorized
        self.denied = False
        self.attempts = 0
        self.saw_pruned = False
        self.feedback = []

    def general_action(self, payload):
        if self.unauthorized and not self.denied:
            self.denied = True
            self.calls -= 1
            return native_call("read_network", {
                "device": "ISP", "operation": "READ_BGP_ROUTE",
                "scope": self.route_scope, "args": {"prefix": self.prefix},
                "purpose": "Unauthorized read",
            })
        if feedback := payload.get("admission_feedback"):
            self.feedback.append(feedback)
        epistemic = payload["context_pack"].get("epistemic_state") or {}
        if epistemic.get("hypotheses"):
            assert not {"audits", "revisions"} & epistemic["hypotheses"][0].keys()
            self.saw_pruned = True
        if payload["final_turn"]:
            return native_call("abstain", {"reason": "Evidence could not be established."})
        return super().general_action(payload)

    def conclusion(self, payload, report_ref=None):
        self.attempts += 1
        proposal = super().conclusion(payload, report_ref)
        if self.always_invalid or self.attempts == 1:
            proposal["causal_adequacy"]["evidence_refs"] = ["ev:missing"]
        return proposal


def command(case_id):
    return StartDiagnosisCommand(
        case_id=case_id, scenario_id="scenario:direct", question="Does CE have the route?",
        requested_read_devices=("CE", "ISP"),
    )


@pytest.mark.asyncio
async def test_invalid_conclusion_recovers_with_evidence_and_preserves_state(tmp_path):
    model = RecoveryModel()
    app, store = _app(tmp_path, model)
    outcome = await app.start(command("case:partd:recover"))
    assert outcome.status is CaseStatus.COMPLETED, outcome.rendered_answer
    assert model.attempts == 2
    assert model.saw_pruned
    assert any(
        row["admission_issue"]["code"] in {"EVIDENCE_NOT_FOUND", "EVIDENCE_NOT_USABLE"}
        and "ev:missing" in str(row["admission_issue"])
        for row in event_rows(outcome, "diagnosis_turn_rejected")
    )
    assert outcome.diagnosis_result.evidence_ids == (model.evidence_id,)
    assert recover_diagnosis_trace(store, "case:partd:recover")["hypothesis_state"] is not None


@pytest.mark.asyncio
async def test_repeated_invalid_evidence_and_unauthorized_read_remain_blocked(tmp_path):
    model = RecoveryModel(always_invalid=True, unauthorized=True)
    app, _ = _app(tmp_path, model, host_policy=HostPolicy(
        readable_devices={"CE"}, allowed_operations={"READ_BGP_ROUTE"},
    ))
    outcome = await app.start(command("case:partd:terminal"))
    assert outcome.status is CaseStatus.ABSTAINED, outcome.rendered_answer
    assert any(
        (row.get("payload") or {}).get("admission_issue", {}).get("code") == "READ_NOT_AUTHORIZED"
        for row in outcome.diagnosis_trace
        if row.get("kind") == "diagnosis_turn_rejected"
    )
    assert model.attempts == 3
    assert outcome.diagnosis_trace[-1]["payload"]["stop_code"] == (
        "DIAGNOSIS_ADMISSION_RETRY_EXHAUSTED"
    )
    reads = event_rows(outcome, "diagnosis_read")
    assert reads, outcome.diagnosis_trace
    assert not any("ISP" in str(row) for row in reads)
