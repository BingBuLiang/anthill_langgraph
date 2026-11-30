"""Direct Evidence conclusions survive production SQLite recovery."""

import json
import subprocess
import sys

import pytest
from test_p4_a_1_vertical_slices import DirectRouteModel, _app

from anthill.case.application import VerificationCaseApplication
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.commands import StartDiagnosisCommand
from anthill.contracts.context_pack import ContextEpochs
from anthill.contracts.enums import CaseStatus
from anthill.network.environment import LabEnvironment

CASE = "case:p4a5-direct"


@pytest.mark.asyncio
async def test_direct_evidence_decision_survives_restart(tmp_path):
    model = DirectRouteModel()
    app, store = _app(tmp_path, model)
    result = await app.start(StartDiagnosisCommand(
        case_id=CASE, scenario_id="scenario:p4a5", question="Does CE have the route?",
        requested_read_devices=("CE", "ISP"),
    ))
    assert result.status is CaseStatus.COMPLETED
    assert result.diagnosis_result.evidence_ids == (model.evidence_id,)
    with store.transaction(write=False) as tx:
        [source] = tx.observations(CASE)
        events = tx.diagnosis_events(CASE)
        assert tx.get(CASE).diagnosis_result == result.diagnosis_result
    epochs = ContextEpochs(config_epoch=source.payload["config_epoch"], state_epoch=source.payload["state_epoch"])
    restarted = VerificationCaseApplication(
        environment=LabEnvironment(lab_name="p4a1-slice", docker_endpoint="unix:///unused",
                                   docker_cli="/unavailable-device-transport"),
        domain_store=SQLiteDomainStore(store.path), allow_model_raw_output=True,
    )
    snapshot = await restarted.recover_diagnosis(CASE, current_epochs=epochs)
    assert snapshot["events"] == list(events)
    assert not snapshot["current_epistemic"]["verified_claims"]
    assert not snapshot["current_epistemic"]["open_assessments"]
    process = subprocess.run(
        [sys.executable, "-c", """
import asyncio, json, sys
from pathlib import Path
from anthill.case.application import VerificationCaseApplication
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.context_pack import ContextEpochs
from anthill.network.environment import LabEnvironment
app = VerificationCaseApplication(
    environment=LabEnvironment(lab_name='p4a1-slice', docker_endpoint='unix:///unused',
                               docker_cli='/unavailable-device-transport'),
    domain_store=SQLiteDomainStore(Path(sys.argv[1])), allow_model_raw_output=True,
)
print(json.dumps(asyncio.run(app.recover_diagnosis(
    sys.argv[2], current_epochs=ContextEpochs.model_validate_json(sys.argv[3]),
))))
""", str(store.path), CASE, epochs.model_dump_json()],
        capture_output=True, text=True, check=True, timeout=15,
    )
    independent = json.loads(process.stdout)
    assert independent["events"] == list(events)
    assert {k: v for k, v in independent["current_epistemic"].items() if k != "metrics"} == {
        k: v for k, v in snapshot["current_epistemic"].items() if k != "metrics"
    }
    assert independent["current_epistemic"]["metrics"]["device_reads"] == 0
    assert independent["current_epistemic"]["metrics"]["llm_calls"] == 0
    with store.transaction(write=False) as tx:
        assert tx.get(CASE).diagnosis_result == result.diagnosis_result
        assert tx.diagnosis_events(CASE) == events


@pytest.mark.asyncio
async def test_identical_diagnosis_event_replay_rejects_conflicting_payload(tmp_path):
    from anthill.contracts.errors import ContractViolation

    model = DirectRouteModel()
    app, store = _app(tmp_path, model)
    result = await app.start(StartDiagnosisCommand(
        case_id=CASE, scenario_id="scenario:p4a5", question="Does CE have the route?",
        requested_read_devices=("CE", "ISP"),
    ))
    assert result.status is CaseStatus.COMPLETED
    with store.transaction() as tx:
        events = tx.diagnosis_events(CASE)
        sequence = next(index for index, row in enumerate(events, 1) if row["kind"] == "diagnosis_turn")
        event = events[sequence - 1]
        tx.append_diagnosis_event(CASE, sequence, event)
        with pytest.raises(ContractViolation, match="conflicting diagnosis event"):
            tx.append_diagnosis_event(CASE, sequence, {**event, "payload": {}})
        assert tx.diagnosis_events(CASE) == events


class FourStateVerificationModel(DirectRouteModel):
    states = ("PROVISIONAL", "SUPPORTED", "REFUTED", "UNDETERMINED")
    proposition = "The route observation is sufficient to explain the CE symptom."

    def __init__(self, final_state):
        super().__init__()
        self.states = tuple(state for state in self.states if state != final_state) + (final_state,)
        self.verifier_states = []
        self.report = None
        self.gda_assessment = "PROVISIONAL" if final_state == "UNDETERMINED" else "UNDETERMINED"

    async def propose(self, role, instructions, payload, schema):
        if role == "diagnosis.scoping" or (role == "diagnosis.general" and not self.calls):
            return await super().propose(role, instructions, payload, schema)
        if role == "diagnosis.verifier":
            if len(self.verifier_states) == len(self.states):
                return schema.model_validate({"action": {
                    "kind": "STOP", "reason": "No further authorized investigation can help.",
                }})
            state = self.states[len(self.verifier_states)]
            self.verifier_states.append(state)
            direct = {
                "assessment": state, "basis_refs": [self.evidence_id],
                "explanation": f"Agent's scoped review is {state}.",
                "limitations": ["The original control-plane condition remains uncertain."],
            }
            if len(self.verifier_states) == 1:
                direct["requires_premise_refs"] = ["assessments[0]"]
                local = {
                    "statement": "A route was observed on CE.", "assessment": "SUPPORTED",
                    "evidence_refs": [self.evidence_id], "explanation": "The active route is present.",
                }
                assessments = [local, direct]
            else:
                prior = payload["progress"].admitted_assessments
                premise = next(record for record in prior if not record.direct_goal_answer)
                direct["requires_premise_refs"] = [premise.premise_id]
                assessments = [direct]
            return schema.model_validate({"action": {"kind": "EVALUATE", "assessments": assessments}})
        assert role == "diagnosis.general"
        self.calls += 1
        if self.calls == 2:
            self.evidence_id = payload["context_pack"]["evidence_summary"][0]["evidence_id"]
            return schema.model_validate({
                "hypotheses": [{
                    "ref": "H", "mechanism": "A route failure explains the incident.",
                    "rationale": "A broader hypothesis about the fault.", "fault_targets": ["CE"],
                }],
                "action": {
                    "kind": "VERIFY_OPEN", "hypothesis_ref": "H", "question": self.proposition,
                    "targets": [{
                        "device": "CE", "vrf": "default", "afi_safi": "ipv4",
                        "table": "loc_rib", "prefix": "10.10.10.0/24",
                    }],
                },
            })
        self.report = payload["feedback"]
        hypothesis = payload["context_pack"]["epistemic_state"]["hypotheses"][0]
        assert hypothesis.get("evidence_assessment") is None
        return schema.model_validate({
            "hypotheses": [{
                "ref": "H",
                "rationale": "The Verifier addressed a scoped proposition. The full incident is open.",
                "evidence_assessment": self.gda_assessment,
                "supports": [{"meaning": "The observed route", "basis_ids": [self.evidence_id]}],
            }],
            "action": {"kind": "ABSTAIN", "reason": "The investigation leaves a material gap."},
        })


@pytest.mark.asyncio
@pytest.mark.parametrize("final_state", FourStateVerificationModel.states)
async def test_four_states_flow_to_gda_without_auto_stop_and_survive_sqlite_recovery(
    tmp_path, final_state,
):
    model = FourStateVerificationModel(final_state)
    app, store = _app(tmp_path, model)
    result = await app.start(StartDiagnosisCommand(
        case_id=CASE, scenario_id="scenario:p4a5", question="Does CE have the route?",
        requested_read_devices=("CE", "ISP"),
    ))
    assert result.status is CaseStatus.ABSTAINED
    assert model.verifier_states == list(model.states), [
        (row["kind"], row["payload"]) for row in result.diagnosis_trace
        if row["kind"] in {"diagnosis_turn_rejected", "verification_report"}
    ]
    report = model.report
    assert report.goal_question == model.proposition
    assert report.agent_assessment.status == final_state
    assert report.agent_assessment.explanation == f"Agent's scoped review is {final_state}."
    assert report.agent_assessment.limitations
    assert report.status.value == "UNRESOLVED"
    assert report.stop_reason == "PLANNER_STOP_SUGGESTED"
    assert report.finding_refs == ()
    assert report.evidence_refs == (model.evidence_id,)
    assert result.partial_diagnosis["open_assessments"][0]["assessment"]["status"] == final_state
    local, *direct = report.accepted_assessments
    assert [row.proposal.assessment for row in direct] == list(model.states)
    assert all(row.proposal.evidence_refs == (model.evidence_id,) for row in direct)
    assert all(row.proposal.requires_premise_refs == (local.premise_id,) for row in direct)
    assert [row.previous_assessment_ref for row in direct] == [
        None, *(row.assessment_id for row in direct[:-1]),
    ]

    with store.transaction(write=False) as tx:
        [source] = tx.observations(CASE)
        events = tx.diagnosis_events(CASE)
    epochs = ContextEpochs(config_epoch=source.payload["config_epoch"],
                           state_epoch=source.payload["state_epoch"])
    restarted = VerificationCaseApplication(
        environment=LabEnvironment(lab_name="p4a1-slice", docker_endpoint="unix:///unused",
                                   docker_cli="/unavailable-device-transport"),
        domain_store=SQLiteDomainStore(store.path), allow_model_raw_output=True,
    )
    snapshot = await restarted.recover_diagnosis(CASE, current_epochs=epochs)
    assert snapshot["events"] == list(events)
    [current] = snapshot["current_epistemic"]["open_assessments"]
    assert current["assessment"]["status"] == final_state, json.dumps(current)
    [hypothesis] = snapshot["current_epistemic"]["epistemic_state"]["hypotheses"]
    assert hypothesis["evidence_assessment"] == model.gda_assessment
    assert current["assessment"]["basis_assessment_refs"] == [direct[-1].assessment_id]
    graph = snapshot["current_epistemic"]["explanation_graph"]
    nodes = {node["id"]: node for node in graph["nodes"] if node["kind"] == "assessment_record"}
    assert [nodes[row.assessment_id]["status"] for row in direct] == list(model.states)
    edges = {(edge["kind"], edge["source"], edge["target"]) for edge in graph["edges"]}
    assert ("DEPENDS_ON", direct[-1].assessment_id, local.assessment_id) in edges
    assert ("REVISED_FROM", direct[-1].assessment_id, direct[-2].assessment_id) in edges
    assert ("DERIVED_FROM", direct[-1].assessment_id, model.evidence_id) in edges

    changed = await restarted.recover_diagnosis(
        CASE, current_epochs=epochs.model_copy(update={"config_epoch": "new-config"}),
    )
    [reopened] = changed["current_epistemic"]["open_assessments"]
    assert reopened["assessment"]["status"] is None
    assert reopened["historical_status"] == final_state
    assert reopened["reopen_reasons"] == ["ASSESSMENT_MATERIAL_CHANGED"]
    assert changed["events"] == list(events)


@pytest.mark.asyncio
async def test_previous_verification_checkpoint_is_rejected_without_rewriting_database(tmp_path):
    from anthill.contracts.errors import ContractViolation

    app, store = _app(tmp_path, DirectRouteModel())
    result = await app.start(StartDiagnosisCommand(
        case_id=CASE, scenario_id="scenario:p4a5", question="Does CE have the route?",
        requested_read_devices=("CE", "ISP"),
    ))
    assert result.status is CaseStatus.COMPLETED
    with store.transaction() as tx:
        old_checkpoint = {
            "kind": "verification_assessment_committed", "payload": {},
            "epistemic_commit": {"schema_version": 1},
        }
        tx.append_diagnosis_event(CASE, len(tx.diagnosis_events(CASE)) + 1, old_checkpoint)
        before = tx.diagnosis_events(CASE)
    with pytest.raises(ContractViolation, match="EPISTEMIC_SCHEMA_UNSUPPORTED.*new Case"):
        await app.recover_diagnosis(CASE)
    with store.transaction(write=False) as tx:
        assert tx.diagnosis_events(CASE) == before
