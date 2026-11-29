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


@pytest.mark.asyncio
async def test_resume_projection_preserves_analysis_revisions_and_local_history(tmp_path):
    from test_p4_a_2_vertical_slices import CE_MTU, premise

    analysis = {
        "assessment_tier": 3, "assessment_scope": "OSPF adjacency in the incident",
        "causal_scope": "ACTUAL_FAULT_CONTRIBUTION", "rationale": "The target asks about cause.",
    }
    update = {"rationale": "First check the local MTU before looking for an event."}
    local = premise(
        CE_MTU, tier=1, causal_scope=None, conclusion_scope="CE interface under investigation",
        addresses_refs=["h1"],
    )
    evaluate = {"kind": "EVALUATE", "assessments": [local]}
    model = Investigation([
        {"goal_analysis": analysis, "action": evaluate},
        {"goal_analysis": update, "action": evaluate},
        {"goal_analysis": update, "action": {"kind": "STOP", "reason": "Need field evidence."}},
    ], targets=[{"device": "CE"}])
    _, report, store = await run(tmp_path, model)
    assert [row["rationale"] for row in report["goal_analysis_history"]] == [
        analysis["rationale"], update["rationale"],
    ]
    assert report["agent_assessment"]["plan_revision"] == 1
    assert report["accepted_assessments"][0]["proposal"]["tier"] == 1
    snapshot = await recover(application(store.path), ContextEpochs())
    [recovered] = snapshot["current_epistemic"]["open_assessments"]
    assert recovered["goal_analysis_history"] == report["goal_analysis_history"]
    assert not any(
        "EPISTEMIC_HISTORY_INVALID" in item
        for item in snapshot["current_epistemic"]["history_limitations"]
    )
