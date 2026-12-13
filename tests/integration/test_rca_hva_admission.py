"""Independent real-wire judgments; no result may borrow support from another subject."""

from collections import Counter

import pytest
from test_runtime_evaluation import (
    CASE,
    FACT,
    GDA,
    HVA,
    INSPECT,
    WAIT,
    append_observation,
    diagnose,
    proposal,
)

from anthill.case.records import CaseStatus
from anthill.host.report_authority import evaluation_delivered
from anthill.host.resources import BudgetResource
from anthill.infrastructure.diagnosis_trace import recover_diagnosis_trace
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

SECOND = "ev:review:state"
PRIVATE_COUNTER = "The second record contradicts the assumed closed state."


async def run_pair(tmp_path, monkeypatch, *, mode, conflict=False):
    """Two independent REQUESTs through one persistent HVA, with distinct evidence."""
    store = SQLiteDomainStore(tmp_path / "reviews.db")
    subjects, reports, requests = [], [], []
    counts = Counter()

    def request(target):
        return "request", {
            "receiver": HVA,
            "content": "Inspect just this candidate.",
            "references": [target],
        }

    def respond(ctx):
        actor = ctx["capability"]
        counts[actor] += 1
        n = counts[actor]
        feedback = ctx["workbench"]["feedback"]
        if ctx["capability"] == GDA:
            if n == 1:
                append_observation(store)
                append_observation(store, SECOND)
                return [
                    (
                        "propose_hypotheses",
                        {
                            "hypotheses": [
                                {
                                    "mechanism": name,
                                    "rationale": "An independent cause.",
                                    "fault_targets": ["EXAMPLE"],
                                }
                                for name in ["The record is closed.", "A later entry is missing."][
                                    : 1 if conflict else 2
                                ]
                            ]
                        },
                    ),
                    INSPECT,
                ]
            if n == 2:
                subjects.extend(feedback[0]["result"]["hypotheses"])
                return [request(subjects[0]), WAIT]
            if n == 3:
                assert len(reports) == 1
                return [request(subjects[-1]), WAIT]
            if n == 4:
                assert len(reports) == 2
                if mode == "source_invalidated":
                    with store.transaction() as tx:
                        tx.mark_evidence_invalid(CASE, SECOND, "Source withdrawn")
                if conflict:
                    return [proposal(subjects[0], [reports[1]])]
                name, args = proposal(subjects[0], [reports[0]], second=subjects[1])
                args["selected"][1]["evaluations"] = [reports[1]]
                if mode == "swap":
                    args["selected"][1]["evaluations"] = [reports[0]]
                    args["selected"][0]["evaluations"] = [reports[1]]
                if mode == "unexplained":
                    args["explained_symptoms"] = [
                        {
                            "symptom": "symptom-1",
                            "explanation": "Only one factor.",
                            "hypotheses": subjects[:1],
                        },
                    ]
                return [(name, args)]
            if n == 5:
                assert feedback[-1]["outcome"] == "EXECUTED", feedback
                if mode == "late_recipient_denial":
                    with store.transaction() as tx:
                        tx.mark_evidence_invalid(CASE, FACT, "Late loss of support")
                adopted = reports[1:] if conflict else reports
                return [
                    (
                        "finish",
                        {
                            "content": "Complete explanation.",
                            "references": [feedback[-1]["result"], *adopted],
                        },
                    )
                ]
            return [WAIT]
        assert ctx["capability"] == HVA
        if n in {1, 4}:
            [request_message] = [
                item["message"]
                for item in ctx["events"]
                if item.get("message", {}).get("primitive") == "REQUEST"
            ]
            requests.append(request_message["message_id"])
            assert request_message["references"] == [subjects[0 if conflict else len(requests) - 1]]
            assert requests[-1] in ctx["inbound"]
        index = len(requests) - 1
        fact = SECOND if index == 0 else FACT
        target = subjects[0 if conflict else index]
        stage = (n - 1) % 3 + 1
        current = requests[-1]
        if stage == 1:
            return [("inspect_evidence", {"ref": fact})]
        if stage == 2:
            review = {
                "target_ref": target,
                "coverage": "PARTIAL" if index and mode == "PARTIAL" else "FULL_MECHANISM",
                "verdict": (
                    "REFUTED"
                    if conflict and not index
                    else mode
                    if index and mode in {"PROVISIONAL", "UNDETERMINED", "REFUTED"}
                    else "SUPPORTED"
                ),
                "references": [fact],
                "content": PRIVATE_COUNTER if conflict and not index else "This record is closed.",
            }
            calls = []
            if index and mode == "attempt_override":
                calls.append(
                    ("evaluate_independently", {
                        "request_id": current,
                        "evaluation": {**review, "reviewed_report_refs": [reports[0]]},
                    })
                )
            if index and mode == "forged_producer":
                calls.append(("evaluate_independently", {
                    "request_id": current, "evaluation": {**review, "actor": GDA},
                }))
            if index and mode == "ungrounded_then_corrected":
                calls.append(("evaluate_independently", {
                    "request_id": current, "evaluation": {**review, "references": []},
                }))
            if index and mode == "unknown_then_corrected":
                calls.append(
                    (
                        "report",
                        {"request_id": current, "content": "Review", "references": ["v:unknown"]},
                    )
                )
            return [
                *calls, ("evaluate_independently", {"request_id": current, "evaluation": review}),
            ]
        if stage == 3:
            if len(feedback) == 2:
                assert feedback[0]["outcome"] == "REJECTED", feedback
            assert feedback[-1]["outcome"] == "EXECUTED", feedback
            ref = feedback[-1]["result"]["evaluation_ref"]
            reports.append(ref)
            if mode == "recipient_denied" and not index:
                return [("inform", {"receiver": GDA, "content": "In progress."}), WAIT]
            return [
                (
                    "report",
                    {
                        "request_id": current,
                        "references": [ref],
                        "content": "See the cited evaluation.",
                    },
                ),
                WAIT,
            ]
        raise AssertionError(feedback)

    result, wires = await diagnose(store, monkeypatch, respond)
    with SQLiteDomainStore(store.path).transaction(write=False) as tx:
        case = tx.get(CASE)
        owner = tx.execution(CASE)[0]
        assert result.diagnosis_result == case.diagnosis_result
        log = tx.diagnosis_events(CASE)
        ledger = tx.budget(CASE)[1]
        assert ledger.used[BudgetResource.LLM_CALL] == len(wires)
        assert not ledger.reservations
        reviews = [e for e in log if e["kind"] == "independent_evaluation"]
        assert [row["request_id"] for row in reviews] == requests and len(set(requests)) == 2
        assert {row["actor"] for row in reviews} == {HVA}
        assert [row["ref"] for row in reviews] == reports
        assert all(
            row["evaluation"]["references"][0].split("@")[0] == fact
            for row, fact in zip(reviews, (SECOND, FACT), strict=True)
        )
        assert evaluation_delivered(tx, CASE, owner, reports[0]) == (mode != "recipient_denied")
        assert evaluation_delivered(tx, CASE, owner, reports[1])
        assert not tx.relations(CASE)
        [finish] = [e for e in log if e["kind"] == "action" and e["name"] == "finish"]
        assert tx.get(CASE).status == result.status
    restored = recover_diagnosis_trace(store, CASE)
    assert restored["checkpoint_status"] == "COMPLETE"
    return result, finish, wires, reviews


@pytest.mark.parametrize(
    "second_outcome",
    [
        "SUPPORTED",
        "PARTIAL",
        "PROVISIONAL",
        "UNDETERMINED",
        "REFUTED",
        "swap",
        "unexplained",
        "ungrounded_then_corrected",
    ],
)
async def test_rca_checks_each_selected_mechanism_with_confirmed_evaluations(
    tmp_path,
    monkeypatch,
    second_outcome,
):
    result, finish, _, reviews = await run_pair(tmp_path, monkeypatch, mode=second_outcome)
    if second_outcome in {"SUPPORTED", "ungrounded_then_corrected"}:
        assert result.status == CaseStatus.COMPLETED
        assert tuple(r["ref"] for r in reviews) == result.diagnosis_result.proposal.evaluation_refs
        assert len(result.diagnosis_result.proposal.evaluations_by_hypothesis) == 2
        assert finish["outcome"] == "ACCEPTED"
    else:
        assert result.status == CaseStatus.STOPPED and not result.diagnosis_result
        assert finish["outcome"] == "REJECTED", finish
