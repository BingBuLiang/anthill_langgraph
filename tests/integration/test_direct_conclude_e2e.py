"""Direct evidence-to-conclusion flow through the application and SQLite."""

import pytest
from gda_fixtures import validate_scripted_turn
from test_p4_a_1_vertical_slices import _app
from test_p4_a_2_vertical_slices import event_rows

from anthill.contracts.commands import StartDiagnosisCommand
from anthill.contracts.diagnosis import AlternativeJudgment, DecisionBasis, FaultAnchor
from anthill.contracts.enums import CaseStatus


def test_conclusion_schema_uses_evidence_references():
    for model in (FaultAnchor, DecisionBasis, AlternativeJudgment):
        assert "finding_refs" not in model.model_json_schema()["properties"]


class DirectConclusionModel:
    def __init__(self, invalid=False, prior=False, cli=False):
        self.cli = cli
        self.calls = 0
        self.invalid = invalid
        self.prior = prior
        self.roles = []
        self.evidence_id = None

    async def propose(self, role, instructions, payload, schema):
        self.roles.append(role)
        if role == "diagnosis.scoping":
            return validate_scripted_turn(schema, payload, {"goal": {"symptoms": [{
                "symptom_id": "s1", "description": "CE has a route", "object_hints": ["CE"],
            }]}})
        assert role == "diagnosis.general"
        self.calls += 1
        if self.calls == 1:
            if self.cli:
                return schema.model_validate({"action": {"kind": "READ_CLI", "request": {
                    "device": "CE", "command": "show ip ospf neighbor json",
                    "purpose": "Inspect CE route",
                }}})
            return schema.model_validate({"action": {"kind": "READ_NETWORK", "request": {
                "device": "CE", "operation": "READ_BGP_ROUTE",
                "scope": {"vrf": "default", "afi_safi": "ipv4", "table": "loc_rib"},
                "args": {"prefix": "10.10.10.0/24"},
                "purpose": "Inspect CE route",
            }}})
        pack = payload["context_pack"]
        assert pack.get("evidence_summary"), (pack, payload.get("admission_feedback"))
        evidence = pack["evidence_summary"][0]
        self.evidence_id = evidence["evidence_id"]
        hyp = {
            "ref": "H", "mechanism": "The route is present", "rationale": "CE reports the route",
            "fault_targets": ["CE"],
            "supports": [{"meaning": "The observed route", "basis_ids": [self.evidence_id]}],
        }
        if self.prior and self.calls == 2:
            return schema.model_validate({
                "hypotheses": [hyp], "action": {"kind": "LOAD_SKILL", "request": {
                    "query": "BGP", "purpose": "Context",
                }},
            })
        if self.invalid and self.calls > 2:
            return schema.model_validate({"action": {"kind": "ABSTAIN", "reason": "Invalid basis"}})
        basis = "ev:missing" if self.invalid else self.evidence_id
        return schema.model_validate({"hypotheses": [] if self.prior else [hyp], "action": {
            "kind": "CONCLUDE", "selected_hypotheses": ["H"],
            "anchors": [{"hypothesis_ref": "H", "kind": "NON_CONFIGURATION", "device": "CE",
                         "subject_key": evidence["subject_key"], "evidence_ref": self.evidence_id,
                         "contribution": "Route observed"}],
            "causal_adequacy": {
                "rationale": "Route explains observation", "evidence_refs": [basis],
            },
            "explained_symptoms": ["s1"],
        }})


@pytest.mark.asyncio
@pytest.mark.parametrize("prior", [False, True])
async def test_direct_evidence_conclusion_persisted(tmp_path, prior):
    model = DirectConclusionModel(prior=prior)
    app, store = _app(tmp_path, model)
    outcome = await app.start(StartDiagnosisCommand(
        case_id="case:direct", scenario_id="scenario:direct", question="Does CE have the route?",
        requested_read_devices=("CE", "ISP"),
    ))
    assert outcome.status is CaseStatus.COMPLETED, outcome.diagnosis_trace[-8:]
    assert outcome.diagnosis_result.evidence_ids == (model.evidence_id,)
    assert outcome.diagnosis_result.finding_refs == ()
    assert "diagnosis.verifier" not in model.roles
    with store.transaction(write=False) as tx:
        assert tx.get("case:direct").diagnosis_result == outcome.diagnosis_result
    turn = event_rows(outcome, "diagnosis_turn")[-1]
    assert turn["host_admission"] == "ACCEPTED_GROUNDED_AGENT_JUDGMENT"
    assert next(check for check in turn["host_checks"] if check["code"] == "C2")["passed"] is True
    stopped = event_rows(outcome, "diagnosis_stopped")[-1]
    hypothesis = next(row for row in stopped["epistemic_state"]["hypotheses"] if row["ref"] == "H")
    assert hypothesis["explanation_status"] == "ADEQUATE"
    assert stopped["l5_input"]["conclude_eligible"] is True


@pytest.mark.asyncio
async def test_raw_cli_evidence_can_conclude_without_verifier(tmp_path):
    model = DirectConclusionModel(cli=True)
    app, store = _app(tmp_path, model)
    outcome = await app.start(StartDiagnosisCommand(
        case_id="case:raw-direct", scenario_id="scenario:direct", question="Does CE have the route?",
        requested_read_devices=("CE", "ISP"),
    ))
    assert outcome.status is CaseStatus.COMPLETED, outcome.diagnosis_trace[-8:]
    assert outcome.diagnosis_result.evidence_ids == (model.evidence_id,)
    assert outcome.diagnosis_result.finding_refs == ()
    assert "diagnosis.verifier" not in model.roles
    with store.transaction(write=False) as tx:
        assert tx.evidence("case:raw-direct")[0].fact["kind"] == "raw_cli"


@pytest.mark.asyncio
async def test_invalid_decision_evidence_is_rejected(tmp_path):
    model = DirectConclusionModel(invalid=True)
    app, _ = _app(tmp_path, model)
    outcome = await app.start(StartDiagnosisCommand(
        case_id="case:invalid", scenario_id="scenario:direct", question="Does CE have the route?",
        requested_read_devices=("CE", "ISP"),
    ))
    assert outcome.status is CaseStatus.ABSTAINED
    assert any(
        "INVALID_DECISION_EVIDENCE" in row["reason"]
        for row in event_rows(outcome, "diagnosis_turn_rejected")
    )
    assert outcome.diagnosis_result is None


async def test_selected_refuted_hypothesis_cannot_complete_case(tmp_path):
    class ContradictoryConclusion(DirectConclusionModel):
        async def propose(self, role, instructions, payload, schema):
            if role == "diagnosis.general" and self.calls == 2:
                feedback = payload["admission_feedback"]
                assert feedback["code"] == "SELECTED_HYPOTHESIS_REFUTED"
                assert "H" in feedback["reason"] and "ABSTAIN" in feedback["reason"]
                return schema.model_validate({"action": {
                    "kind": "ABSTAIN", "reason": "The selected mechanism was refuted.",
                }})
            turn = await super().propose(role, instructions, payload, schema)
            if role == "diagnosis.general" and self.calls == 2:
                data = turn.model_dump(mode="json")
                data["action"]["alternatives"] = [{
                    "hypothesis_ref": "H", "disposition": "REFUTED",
                    "rationale": "The evidence refutes this mechanism.",
                    "evidence_refs": [self.evidence_id],
                }]
                return schema.model_validate(data)
            return turn

    model = ContradictoryConclusion()
    app, store = _app(tmp_path, model)
    case_id = "case:refuted"
    result = await app.start(StartDiagnosisCommand(
        case_id=case_id, scenario_id="scenario:refuted", question="Does CE have the route?",
        requested_read_devices=("CE",),
    ))
    assert result.status is CaseStatus.ABSTAINED
    assert result.diagnosis_result is None
    with store.transaction(write=False) as tx:
        assert tx.get(case_id).diagnosis_result is None
