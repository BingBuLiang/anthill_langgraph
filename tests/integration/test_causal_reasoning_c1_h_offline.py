"""Rejected non-owner HANDOFF preserves the request and all contrary knowledge."""

from collections import Counter

import pytest

from anthill.case.records import CaseStatus
from anthill.host.report_authority import evaluation_delivered
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

from test_runtime_evaluation import (
    CASE, FACT, GDA, HVA, INSPECT, WAIT, append_observation, diagnose, proposal,
)


@pytest.mark.parametrize("earlier_verdict", ["PROVISIONAL", "REFUTED"])
async def test_persistent_hva_cannot_handoff_or_erase_valid_refutation(
    earlier_verdict, tmp_path, monkeypatch,
):
    store = SQLiteDomainStore(tmp_path / "transfer.db")
    turns = Counter()
    refs = {}

    def assess(verdict):
        return "evaluate_independently", {
            "request_id": refs["request"],
            "evaluation": {
                "target_ref": refs["target"], "coverage": "FULL_MECHANISM",
                "verdict": verdict, "references": [FACT],
                "content": "Independently interpret the status of the recorded operation.",
            },
        }

    def respond(context):
        role = context["capability"]
        actor = context["instance_handle"]
        turns[actor] += 1
        n = turns[actor]
        feedback = context["workbench"]["feedback"]
        if role == GDA:
            if n == 1:
                append_observation(store)
                return [("propose_hypotheses", {"hypotheses": [{
                    "mechanism": "A closed state prevents the operation.",
                    "rationale": "Compare the state record with the blocked operation.",
                    "fault_targets": ["EXAMPLE"],
                }]}), INSPECT]
            if n == 2:
                [refs["target"]] = feedback[0]["result"]["hypotheses"]
                return [("request", {
                    "receiver": HVA, "content": "Independently evaluate the whole mechanism.",
                    "references": [refs["target"]],
                }), WAIT]
            if n == 3:
                [event] = context["events"]
                assert event["message"]["references"] == [refs["current"]]
                assert event["message"]["sender"] == refs["original"]
                return [proposal(refs["target"], [refs["current"]])]
            if n == 4:
                [draft] = feedback
                if earlier_verdict == "REFUTED":
                    assert draft["outcome"] == "REJECTED"
                    return [WAIT]
                return [("finish", {
                    "content": "Decide on the entire mechanism.",
                    "references": [draft["result"], refs["current"]],
                }), WAIT]
            return [WAIT]

        assert role == HVA
        if n == 1:
            refs["original"] = actor
            [refs["request"]] = context["inbound"]
            return [INSPECT]
        assert context["inbound"] == [refs["request"]]
        assert actor == refs["original"]
        if n == 2:
            return [assess(earlier_verdict), ("handoff", {
                "receiver": GDA, "content": "I do not own the root task.",
            })]
        if n == 3:
            refs["former"] = feedback[0]["result"]["evaluation_ref"]
            assert feedback[1]["outcome"] == "REJECTED"
            return [assess("SUPPORTED")]
        refs["current"] = feedback[0]["result"]["evaluation_ref"]
        return [("report", {
            "request_id": refs["request"], "content": "Fresh assessment from the same role.",
            "references": [refs["current"]],
        }), WAIT]

    result, _ = await diagnose(store, monkeypatch, respond)
    accepted = earlier_verdict == "PROVISIONAL"
    assert result.status is (CaseStatus.COMPLETED if accepted else CaseStatus.STOPPED)
    with store.transaction(write=False) as tx:
        owner, _ = tx.execution(CASE)
        events = tx.diagnosis_events(CASE)
        assert not tx.relations(CASE)
        reviews = [e for e in events if e["kind"] == "independent_evaluation"]
        assert [row["actor"] for row in reviews] == [refs["original"], refs["original"]]
        assert [row["request_id"] for row in reviews] == [refs["request"], refs["request"]]
        assert tx.message(CASE, refs["request"])["receiver"] == refs["original"]
        assert evaluation_delivered(tx, CASE, owner, refs["current"])
        assert not evaluation_delivered(tx, CASE, owner, refs["former"])
        [finish] = [e for e in events if e["kind"] == "action" and e["name"] == ("finish" if accepted else "propose_result")]
        assert finish["outcome"] == ("ACCEPTED" if accepted else "REJECTED")
        if not accepted:
            assert finish["reason_code"] == "RCA_CONTESTED_MECHANISM"
            assert not tx.get(CASE).diagnosis_result
