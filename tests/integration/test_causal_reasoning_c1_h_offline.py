"""Rejected non-owner HANDOFF preserves the request and all contrary knowledge."""

from collections import Counter

import pytest

from anthill.host.report_authority import formal_reports
from anthill.case.records import CaseStatus
from anthill.host.history import delivered_messages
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
        return "report", {
            "request_id": refs["request"],
            "reviews": [{
                "target_ref": refs["target"], "coverage": "FULL_MECHANISM",
                "verdict": verdict, "references": [FACT],
                "reason": "Independently interpret the status of the recorded operation.",
            }],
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
                refs["former"] = context["events"][0]["message"]["message_id"]
                return [("request", {"receiver": HVA,"content":"Check again.","references":[refs["target"]]}),WAIT]
            if n == 4:
                [event] = context["events"]
                refs["current"] = event["message"]["message_id"]
                assert event["message"]["sender"] == refs["original"]
                return [proposal(refs["target"], [refs["current"]])]
            if n == 5:
                [draft] = feedback
                if earlier_verdict == "REFUTED":
                    assert draft["outcome"] == "REJECTED"
                    return [WAIT]
                return [("finish", {
                    "content": "Decide on the entire mechanism.",
                    "references": [draft["result"]],
                }), WAIT]
            return [WAIT]

        assert role == HVA
        if n == 1:
            refs["original"] = actor
            [refs["request"]] = context["inbound"]
            return [INSPECT]
        assert actor == refs["original"]
        if n == 2:
            return [("handoff", {"receiver":GDA, "content":"I do not own the root task."}),
                    assess(earlier_verdict),WAIT]
        assert n == 3 and feedback[0]["outcome"] == "REJECTED"
        [refs["second"]] = context["inbound"]
        refs["request"] = refs["second"]
        return [assess("SUPPORTED"),WAIT]

    result, _ = await diagnose(store, monkeypatch, respond)
    accepted = earlier_verdict == "PROVISIONAL"
    assert result.status is (CaseStatus.COMPLETED if accepted else CaseStatus.STOPPED)
    with store.transaction(write=False) as tx:
        owner, _ = tx.execution(CASE)
        events = tx.diagnosis_events(CASE)
        assert not tx.relations(CASE)
        reviews = list(formal_reports(tx, CASE))
        assert [row["sender"] for row in reviews] == [refs["original"]]*2
        assert len({row["request_id"] for row in reviews}) == 2
        assert tx.message(CASE, refs["request"])["receiver"] == refs["original"]
        assert (refs["current"] in dict(delivered_messages(tx, CASE, owner)))
        assert (refs["former"] in dict(delivered_messages(tx, CASE, owner)))
        [finish] = [e for e in events if e["kind"] == "action" and e["name"] == ("finish" if accepted else "propose_result")]
        assert finish["outcome"] == ("ACCEPTED" if accepted else "REJECTED")
        if not accepted:
            assert finish["reason_code"] == "RCA_CONTESTED_MECHANISM"
            assert not tx.get(CASE).diagnosis_result
