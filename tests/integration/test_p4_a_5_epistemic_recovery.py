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
