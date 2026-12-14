"""Causal closure consumes an actual verified REPORT, not an early progress notification."""

from collections import Counter

import pytest

from anthill.case.records import CaseStatus
from anthill.host.history import delivered_messages
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

from test_runtime_evaluation import (
    CASE, FACT, GDA, HVA, INSPECT, WAIT, append_observation, diagnose, proposal,
)


@pytest.mark.parametrize("verdict", ["SUPPORTED", "REFUTED", "PROVISIONAL"])
async def test_inform_then_actual_report_preserves_request_and_blocks_review_guess(
    verdict, tmp_path, monkeypatch,
):
    store = SQLiteDomainStore(tmp_path / "state.db")
    turns = Counter()
    refs = {}

    def finish(candidate):
        return "finish", {
            "note": "The result depends on the actual independent review.",
            "results": [candidate],
        }

    def respond(context):
        role = context["capability"]
        turns[role] += 1
        n = turns[role]
        feedback = context["workbench"]["feedback"]
        if role == GDA:
            if n == 1:
                append_observation(store)
                return [("record_hypotheses", {"hypotheses": [{
                    "mechanism": "A closed state prevents the recorded operation.",
                    "rationale": "The observed state gate can prevent the write.",
                    "fault_targets": ["EXAMPLE"],
                }]}), INSPECT]
            if n == 2:
                [refs["target"]] = feedback[0]["result"]["hypotheses"]
                return [("request", {
                    "receiver": HVA, "content": "Independently assess this causal mechanism.",
                    "targets": [refs["target"]],
                }), WAIT]
            if n == 3:
                [event] = context["events"]
                assert event["message"]["primitive"] == "INFORM"
                assert not event["message"]["references"]
                assert context["outbound"]
                return [proposal(refs["target"], ["m:unconfirmed"])]
            if n == 4:
                [draft] = feedback
                assert draft["reason_code"] == "RCA_REPORT_NOT_CITED_OR_DELIVERED"
                assert draft["detail"][0]["field_path"] == "reports[0]"
                assert draft["result"]["status"] == "REJECTED"
                assert "result" not in draft["result"]
                # Neither the pending review nor an invented draft can bypass FINISH.
                return [finish("result:absent"), WAIT]
            if n == 5:
                assert feedback[0]["outcome"] == "REJECTED"
                assert feedback[0]["reason_code"] == "FINISH_PROPOSAL_REQUIRED"
                assert feedback[0]["detail"][0]["field_path"] == "results[0]"
                [request] = context["outbound"]
                assert request == refs["request"]
                return [("inform", {"receiver": HVA, "content": "Send your finished assessment."}), WAIT]
            if n == 6:
                [event] = context["events"]
                assert event["message"]["primitive"] == "REPORT"
                refs["report"] = event["message"]["message_id"]
                assert not context["outbound"]
                return [proposal(refs["target"], [refs["report"]])]
            if n == 7:
                [draft] = feedback
                if verdict != "SUPPORTED":
                    assert draft["reason_code"] == ("RCA_CONTESTED_MECHANISM" if verdict == "REFUTED"
                                                    else "RCA_INDEPENDENT_HVA_REPORT_REQUIRED")
                    return [WAIT]
                return [finish(draft["result"]), WAIT]
            return [WAIT]

        assert role == HVA
        if n == 1:
            refs["request"] = context["inbound"][0]
            return [INSPECT]
        if n == 2:
            assert feedback[0]["outcome"] == "EXECUTED"
            return [("inform", {"receiver": GDA, "content":"Still investigating."}),WAIT]
        if n == 3:
            assert refs["request"] in context["inbound"]
            return [("report", {
                "request_id": refs["request"],
                "reviews": [{
                    "target_ref": refs["target"], "coverage": "FULL_MECHANISM",
                    "verdict": verdict, "references": [FACT],
                    "reason": "Examined the power of a state record to explain the missing operation.",
                }],
            }), WAIT]
        return [WAIT]

    result, _ = await diagnose(store, monkeypatch, respond)
    assert result.status is (CaseStatus.COMPLETED if verdict == "SUPPORTED" else CaseStatus.STOPPED)
    with store.transaction(write=False) as tx:
        owner, _ = tx.execution(CASE)
        events = tx.diagnosis_events(CASE)
        finish = [event for event in events if event["kind"] == "action" and event["name"] == "finish"]
        assert [row["outcome"] for row in finish] == (
            ["REJECTED", "ACCEPTED"] if verdict == "SUPPORTED" else ["REJECTED"]
        )
        assert (refs["report"] in dict(delivered_messages(tx, CASE, owner)))
        assert not tx.relations(CASE)
        assert all(event.get("outcome") != "CANCELLED" for event in events)
        if verdict != "SUPPORTED":
            assert tx.get(CASE).diagnosis_result is None
