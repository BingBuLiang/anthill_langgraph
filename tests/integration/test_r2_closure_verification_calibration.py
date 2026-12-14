"""Independently evaluate versioned Claims on the same production dispatch as Hypotheses."""

from collections import Counter

import pytest

from anthill.host.report_authority import formal_reports
from anthill.case.records import CaseStatus
from anthill.host.history import delivered_messages
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

from test_runtime_evaluation import (
    CASE, FACT, GDA, HVA, INSPECT, WAIT, append_observation, diagnose, feedback_from_wire, proposal,
)


@pytest.mark.parametrize("verdict", ["SUPPORTED", "REFUTED", "PROVISIONAL", "UNDETERMINED"])
@pytest.mark.parametrize("workbench", [True, False])
async def test_claim_review_is_valid_report_but_cannot_support_a_different_hypothesis(
    verdict, workbench, tmp_path, monkeypatch,
):
    store = SQLiteDomainStore(tmp_path / "state.db")
    turns = Counter()
    refs = {}
    wires = []

    def respond(context):
        role = context["capability"]
        turns[role] += 1
        n = turns[role]
        feedback = feedback_from_wire(context, wires[-1])
        if role == GDA:
            if n == 1:
                append_observation(store)
                return [("propose_hypotheses", {"hypotheses": [{
                    "mechanism": "A closed state prevents the operation.",
                    "rationale": "Check if a state change explains the missing entry.",
                    "fault_targets": ["EXAMPLE"],
                }]}), INSPECT]
            if n == 2:
                [refs["hypothesis"]] = feedback[0]["result"]["hypotheses"]
                return [("submit_claims", {"claims": [{
                    "ref": "local:state", "statement": "The state record reports a closed state.",
                    "basis_refs": [FACT],
                }]})]
            if n == 3:
                [refs["claim"]] = feedback[0]["result"]["claims"]
                assert refs["claim"].startswith("claim:") and refs["claim"].endswith("@1")
                return [("request", {
                    "receiver": HVA, "content": "Independently examine this local Claim.",
                    "references": [refs["claim"]],
                }), WAIT]
            if n == 4:
                [event] = context["events"]
                refs["report"] = event["message"]["message_id"]
                return [proposal(refs["hypothesis"], [refs["report"]])]
            if n == 5:
                assert feedback[0]["reason_code"] == "RCA_REPORT_TARGET_MISMATCH"
            return [WAIT]

        assert role == HVA and context["inbound"]
        if n == 1:
            [event] = context["events"]
            assert event["message"]["references"] == [refs["claim"]]
            refs["request"] = context["inbound"][0]
            return [("report", {"request_id": context["inbound"][0], "content": "An independent review was omitted."}), INSPECT]
        if n == 2:
            assert feedback[0]["reason_code"] == "REPORT_REVIEWS_REQUIRED"
            [detail] = feedback[0]["detail"]
            assert detail["required_targets"] == detail["missing_targets"] == [refs["claim"]]
            assert detail["reviewed_targets"] == []
            assert "reviews" in detail["next_step"]
            return [("report", {
                "request_id": refs["request"],
                "reviews": [{
                    "target_ref": refs["claim"], "coverage": "PARTIAL", "verdict": verdict,
                    "references": [] if verdict == "UNDETERMINED" else [FACT],
                    "reason": "The local proposition concerns the status indicated by the record.",
                }],
            }), WAIT]

    result, _ = await diagnose(
        store, monkeypatch, respond, workbench_enabled=workbench, submitted=wires,
    )
    assert result.status is CaseStatus.STOPPED
    with store.transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
        [review] = formal_reports(tx, CASE)
        assert review["request_id"] == refs["request"]
        assert review["reviews"][0]["target_ref"] == refs["claim"]
        assert review["reviews"][0]["verdict"] == verdict
        owner, _ = tx.execution(CASE)
        assert (review["message_id"] in dict(delivered_messages(tx, CASE, owner)))
        [finish] = [e for e in events if e["kind"] == "action" and e["name"] == "propose_result"]
        assert finish["outcome"] == "REJECTED"
        assert tx.get(CASE).diagnosis_result is None
