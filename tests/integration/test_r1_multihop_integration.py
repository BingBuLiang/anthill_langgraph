"""Multiple causal selections require individually current independent REPORTs."""

from collections import Counter

import pytest
from test_runtime_evaluation import CASE, FACT, GDA, HVA, WAIT, append_observation, diagnose

from anthill.case.records import CaseStatus
from anthill.host.report_authority import evaluation_delivered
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
                "hypothesis": target, "evaluations": [reports[target]],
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
                    [pin] = message["references"]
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
                    assert feedback[1]["reason_code"] == "RCA_INDEPENDENT_HVA_EVALUATION_REQUIRED"
                    return [WAIT]
                return [("finish", {
                    "content": "Adopt both mechanisms only if the formal requirements hold.",
                    "references": [*(row["result"] for row in feedback), *reports.values()],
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
        index, step = divmod(n - 1, 3)
        target = targets[index]
        if step == 0:
            assert requests[target] in context["inbound"]
            return [("inspect_evidence", {"ref": FACTS[index]})]
        if step == 1:
            return [("evaluate_independently", {
                "request_id": requests[target],
                "evaluation": {
                    "target_ref": target, "coverage": "FULL_MECHANISM",
                    "verdict": "SUPPORTED" if index == 0 or supported else "PROVISIONAL",
                    "references": [FACTS[index]],
                    "content": "The recorded fact informs just this versioned mechanism.",
                },
            })]
        ref = feedback[0]["result"]["evaluation_ref"]
        proper = ("report", {
            "request_id": requests[target], "content": "Independent check complete.",
            "references": [ref],
        })
        if index == 0:
            wrong = ("report", {"request_id": requests[targets[1]], "content": "Wrong request.",
                                "references": [ref]})
            return [wrong, proper]
        return [proper, WAIT]

    result, _ = await diagnose(store, monkeypatch, respond)
    assert result.status is (CaseStatus.COMPLETED if supported else CaseStatus.STOPPED)
    with store.transaction(write=False) as tx:
        owner, _ = tx.execution(CASE)
        assert len(set(requests.values())) == 2
        assert [role for role in tx.instances(CASE) if role == HVA] == [HVA]
        assert all(evaluation_delivered(tx, CASE, owner, ref) for ref in reports.values())
        journal = tx.diagnosis_events(CASE)
        [rejected] = [e for e in journal if e["kind"] == "action"
                      and e["name"] == "report" and e["outcome"] == "REJECTED"]
        assert rejected["reason_code"] == "REPORT_EVALUATION_PROVENANCE"
        for event in journal:
            if event["kind"] == "independent_evaluation":
                target = event["evaluation"]["target_ref"]
                assert event["actor"] == HVA and event["request_id"] == requests[target]
        if supported:
            assert set(result.diagnosis_result.proposal.evaluation_refs) == set(reports.values())
            assert set(result.diagnosis_result.evidence_ids) == set(FACTS)
        else:
            assert result.diagnosis_result is None
