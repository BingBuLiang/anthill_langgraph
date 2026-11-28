import pytest
from test_p4_a_2_vertical_slices import Investigation, run
from test_p4_a_5_epistemic_recovery import application, recover

from anthill.contracts.context_pack import ContextEpochs


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["report", "checkpoint"])
async def test_analysis_checkpoint_and_report_consistency(tmp_path, change):
    analysis = {"assessment_tier": 1, "assessment_scope": "CE eth0 MTU",
                "rationale": "The question asks about the interface MTU."}
    model = Investigation([
        {"goal_analysis": analysis, "action": {"kind": "STOP", "reason": "No evidence yet."}},
    ], targets=[{"device": "CE"}], question="Does CE eth0 report MTU 1500?")
    _, report, store = await run(tmp_path, model)
    with store.transaction(write=False) as tx:
        events = tx.diagnosis_events("case:p4a2")
    checkpoints = [event["epistemic_commit"] for event in events
                   if event["kind"] == "verification_assessment_committed"]
    assert len(checkpoints) == 1
    assert checkpoints[0]["records"] == []
    assert checkpoints[0]["goal_analysis"] == report["goal_analysis"]

    from sqlite3 import connect
    with connect(store.path) as conn:
        if change == "report":
            conn.execute(
                "UPDATE diagnosis_events SET payload = json_set("
                "payload, '$.payload.goal_analysis.rationale', 'tampered') "
                "WHERE json_extract(payload, '$.kind') = 'verification_report'"
            )
        else:
            conn.execute(
                "UPDATE diagnosis_events SET payload = json_set("
                "payload, '$.epistemic_commit.goal_analysis.rationale', 'tampered') "
                "WHERE json_extract(payload, '$.kind') = 'verification_assessment_committed'"
            )
    snapshot = await recover(
        application(store.path), ContextEpochs(config_epoch="cfg", state_epoch="state"),
    )
    assert "EPISTEMIC_HISTORY_INVALID" in repr(snapshot["current_epistemic"]["history_limitations"])
