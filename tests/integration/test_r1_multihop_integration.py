"""Multiple causal selections require individually current independent REPORTs."""

from collections import Counter

import pytest
from test_runtime_evaluation import CASE, FACT, GDA, HVA, WAIT, append_observation, diagnose

from anthill.host.report_authority import formal_reports
from anthill.case.records import CaseStatus
from anthill.host.history import delivered_messages
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

FACTS = (FACT, "ev:second:state")


@pytest.mark.parametrize("supported", [True, False], ids=["two-independent", "one-provisional"])
async def test_parallel_hva_reports_support_each_mechanism_without_cross_binding(
    supported, tmp_path, monkeypatch,
):
    store = SQLiteDomainStore(tmp_path / "two-roots.db")
    counts = Counter()
    reports, requests = {}, {}
    targets = []
    proposed = False

    def candidate(symptom, index, target):
        return "propose_result", {
            "kind": "CONCLUDE", "summary": "Each proposed cause has separate observations.",
            "selected": [{
                "hypothesis": target, "reports": [reports[target]],
                "anchors": [{"device": "EXAMPLE", "object": "state record", "entry": "closed",
                           "kind": "NON_CONFIGURATION", "evidence": FACTS[index]}],
            }],
            "basis": list(FACTS),
            "explained_symptoms": [{
                "symptom": symptom, "explanation": "The two distinct state checks failed.",
                "hypotheses": [target],
            }],
        }

    def respond(context):
        nonlocal proposed
        role, actor = context["capability"], context["instance_handle"]
        counts[actor] += 1
        n = counts[actor]
        feedback = context["workbench"]["feedback"]
        if role == GDA:
            if n == 1:
                for fact in FACTS:
                    append_observation(store, fact)
                return [("propose_hypotheses", {"hypotheses": [
                    {"mechanism": "The first local control blocks the operation.",
                     "rationale": "Check first status separately.", "fault_targets": ["EXAMPLE"]},
                    {"mechanism": "The second control independently blocks the operation.",
                     "rationale": "Check separate retained status.", "fault_targets": ["EXAMPLE"]},
                ]}), *(("inspect_evidence", {"ref": fact}) for fact in FACTS)]
            if n == 2:
                targets.extend(feedback[0]["result"]["hypotheses"])
                return [*(("request", {"receiver": HVA, "content": "Evaluate independently.",
                                       "references": [target]}) for target in targets), WAIT]
            for event in context["events"]:
                message = event.get("message", {})
                if message.get("primitive") == "REPORT":
                    pin = message["message_id"]
                    assert message["sender"] == HVA
                    target = next(ref for ref, req in requests.items()
                                  if req == message["request_id"])
                    reports[target] = pin
            if len(reports) != 2:
                return [WAIT]
            if not proposed:
                proposed = True
                with store.transaction(write=False) as tx:
                    [symptom] = tx.get(CASE).task.goal.symptoms
                return [candidate(symptom.symptom_id, i, target) for i, target in enumerate(targets)]
            if feedback and feedback[0]["name"] == "propose_result":
                assert feedback[0]["outcome"] == "EXECUTED", feedback
                if not supported:
                    assert feedback[1]["reason_code"] == "RCA_INDEPENDENT_HVA_REPORT_REQUIRED"
                    return [WAIT]
                return [("finish", {
                    "content": "Adopt both mechanisms only if the formal requirements hold.",
                    "references": [row["result"] for row in feedback],
                }), WAIT]
            return [WAIT]

        assert role == HVA
        assert actor == HVA
        if n == 1:
            for item in context["events"]:
                message = item["message"]
                [target] = message["references"]
                requests[target] = message["message_id"]
            assert set(context["inbound"]) == set(requests.values()) and len(requests) == 2
        index, step = divmod(n - 1, 2)
        target = targets[index]
        if step == 0:
            assert requests[target] in context["inbound"]
            return [("inspect_evidence", {"ref": FACTS[index]})]
        if step == 1:
            proper = ("report", {
                "request_id": requests[target],
                "reviews": [{
                    "target_ref": target, "coverage": "FULL_MECHANISM",
                    "verdict": "SUPPORTED" if index == 0 or supported else "PROVISIONAL",
                    "references": [FACTS[index]],
                    "reason": "The recorded fact informs just this versioned mechanism.",
                }],
            })
        if index == 0:
            wrong = ("report", {**proper[1],"request_id":requests[targets[1]]})
            return [wrong, proper]
        return [proper, WAIT]

    result, _ = await diagnose(store, monkeypatch, respond)
    assert result.status is (CaseStatus.COMPLETED if supported else CaseStatus.STOPPED)
    with store.transaction(write=False) as tx:
        owner, _ = tx.execution(CASE)
        assert len(set(requests.values())) == 2
        assert [role for role in tx.instances(CASE) if role == HVA] == [HVA]
        assert all((ref in dict(delivered_messages(tx, CASE, owner))) for ref in reports.values())
        journal = tx.diagnosis_events(CASE)
        [rejected] = [e for e in journal if e["kind"] == "action"
                      and e["name"] == "report" and e["outcome"] == "REJECTED"]
        assert rejected["reason_code"] == "REPORT_TARGET_MISMATCH"
        for event in formal_reports(tx, CASE):
            target = event["reviews"][0]["target_ref"]
            assert event["sender"] == HVA and event["request_id"] == requests[target]
        if supported:
            assert set(result.diagnosis_result.proposal.report_refs) == set(reports.values())
            assert set(result.diagnosis_result.evidence_ids) == set(FACTS)
        else:
            assert result.diagnosis_result is None
