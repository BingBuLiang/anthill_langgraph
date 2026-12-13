"""Multiple causal selections require individually current independent REPORTs."""

from collections import Counter

import pytest

from anthill.case.records import CaseStatus
from anthill.host.report_authority import evaluation_delivered
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

from test_runtime_evaluation import CASE, FACT, GDA, HVA, WAIT, append_observation, diagnose

FACTS = (FACT, "ev:second:state")


@pytest.mark.parametrize("supported", [True, False], ids=["two-independent", "one-provisional"])
async def test_parallel_hva_reports_support_each_mechanism_without_cross_binding(
    supported, tmp_path, monkeypatch,
):
    store = SQLiteDomainStore(tmp_path / "two-roots.db")
    counts = Counter()
    reports, instances, requests = {}, {}, {}
    targets = []
    proposed = False

    def candidate(symptom):
        return "propose_result", {
            "kind": "CONCLUDE", "summary": "Each proposed cause has separate observations.",
            "selected": [{
                "hypothesis": target, "evaluations": [reports[target]],
                "anchors": [{"device": "EXAMPLE", "object": "state record", "entry": "closed",
                           "kind": "NON_CONFIGURATION", "evidence": FACTS[index]}],
            } for index, target in enumerate(targets)],
            "basis": list(FACTS),
            "explained_symptoms": [{
                "symptom": symptom, "explanation": "The two distinct state checks failed.",
                "hypotheses": targets,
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
                     "rationale": "Check the first status separately.", "fault_targets": ["EXAMPLE"]},
                    {"mechanism": "The second control independently blocks the operation.",
                     "rationale": "Check a separate retained status.", "fault_targets": ["EXAMPLE"]},
                ]}), *(("inspect_evidence", {"ref": fact}) for fact in FACTS)]
            if n == 2:
                targets.extend(feedback[0]["result"]["hypotheses"])
                return [*(("request", {"receiver": HVA, "content": "Evaluate independently.",
                                       "references": [target]}) for target in targets), WAIT]
            for event in context["events"]:
                message = event.get("message", {})
                if message.get("primitive") == "REPORT":
                    [pin] = message["references"]
                    sub = next(target for target, sender in instances.items() if sender == message["sender"])
                    assert requests[sub] == message["request_id"]
                    reports[sub] = pin
            if len(reports) != 2:
                return [WAIT]
            if not proposed:
                proposed = True
                with store.transaction(write=False) as tx:
                    [symptom] = tx.get(CASE).task.goal.symptoms
                return [candidate(symptom.symptom_id)]
            if feedback and feedback[0]["name"] == "propose_result":
                assert feedback[0]["outcome"] == "EXECUTED", feedback
                return [("finish", {
                    "content": "Adopt both mechanisms only if the formal requirements hold.",
                    "references": [feedback[0]["result"], *reports.values()],
                }), WAIT]
            return [WAIT]

        assert role == HVA
        if n == 1:
            [target] = context["events"][0]["message"]["references"]
            instances[target], requests[target] = actor, context["inbound"]
            return [("inspect_evidence", {"ref": FACTS[targets.index(target)]})]
        target = next(target for target, worker in instances.items() if worker == actor)
        index = targets.index(target)
        if n == 2:
            return [("evaluate_independently", {
                "target_ref": target, "coverage": "FULL_MECHANISM",
                "verdict": "SUPPORTED" if index == 0 or supported else "PROVISIONAL",
                "references": [FACTS[index]],
                "content": "The recorded fact informs just this versioned mechanism.",
            })]
        assert n == 3
        return [("report", {"content": "Independent check complete.",
                            "references": [feedback[0]["result"]["evaluation_ref"]]})]

    result, _ = await diagnose(store, monkeypatch, respond)
    assert result.status is (CaseStatus.COMPLETED if supported else CaseStatus.STOPPED)
    with store.transaction(write=False) as tx:
        owner, _ = tx.execution(CASE)
        assert len(set(instances.values())) == len(set(requests.values())) == 2
        assert all(evaluation_delivered(tx, CASE, owner, ref) for ref in reports.values())
        for event in tx.diagnosis_events(CASE):
            if event["kind"] == "independent_evaluation":
                target = event["evaluation"]["target_ref"]
                assert event["actor"] == instances[target] and event["request_id"] == requests[target]
        if supported:
            assert set(result.diagnosis_result.proposal.evaluation_refs) == set(reports.values())
            assert set(result.diagnosis_result.evidence_ids) == set(FACTS)
        else:
            assert result.diagnosis_result is None
