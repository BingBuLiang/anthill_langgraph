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

from anthill.host.report_authority import formal_reports
from anthill.case.records import CaseStatus
from anthill.host.history import delivered_messages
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

    def request(target, content="Inspect just this candidate."):
        return "request", {
            "receiver": HVA,
            "content": content,
            "references": [target],
        }
    if mode == "recipient_denied":
        from anthill.infrastructure.storage.sqlite_store import DomainTransaction
        pending = DomainTransaction.pending

        def hold_first(self, case_id, actor):
            rows = pending(self, case_id, actor)
            return [(seq,e) for seq,e in rows if not (actor==GDA and requests and
                    e.get("outcome")=="REPORTED" and e.get("request_id")==requests[0])]
        monkeypatch.setattr(DomainTransaction, "pending", hold_first)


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
                with store.transaction(write=False) as tx:
                    reports.append(next(formal_reports(tx, CASE))["message_id"])
                assert len(reports) == 1
                if mode == "recipient_denied":
                    assert ctx["events"][0]["message"]["primitive"] == "INFORM"
                    return [request(subjects[-1], "Check the other source."), WAIT]
                return [request(subjects[-1]), WAIT]
            if n == 4:
                reports.append(ctx["events"][0]["message"]["message_id"])
                assert len(reports) == 2
                if mode == "source_invalidated":
                    with store.transaction() as tx:
                        tx.mark_evidence_invalid(CASE, SECOND, "Source withdrawn")
                if conflict:
                    return [proposal(subjects[0], [reports[1]])]
                checks = reports[::-1] if mode == "swap" else reports
                calls = [proposal(target, [review]) for target, review in zip(subjects, checks, strict=True)]
                if mode == "unexplained":
                    calls[1][1]["explained_symptoms"][0]["hypotheses"] = subjects[:1]
                return calls
            if n == 5:
                if any(item["outcome"] == "REJECTED" for item in feedback):
                    return [WAIT]
                assert feedback[-1]["outcome"] == "EXECUTED", feedback
                if mode == "late_recipient_denial":
                    with store.transaction() as tx:
                        tx.mark_evidence_invalid(CASE, FACT, "Late loss of support")
                return [
                    (
                        "finish",
                        {
                            "content": "Complete explanation.",
                            "references": [item["result"] for item in feedback],
                        },
                    )
                ]
            return [WAIT]
        assert ctx["capability"] == HVA
        if n in {1, 3}:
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
        stage = (n - 1) % 2 + 1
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
                "reason": PRIVATE_COUNTER if conflict and not index else "This record is closed.",
            }
            calls = []
            if index and mode == "attempt_override":
                calls.append(
                    ("report", {
                        "request_id": current,
                        "reviews": [{**review, "reviewed_report_refs": [reports[0]]}],
                    })
                )
            if index and mode == "forged_producer":
                calls.append(("report", {
                    "request_id": current, "reviews": [{**review, "actor": GDA}],
                }))
            if index and mode == "ungrounded_then_corrected":
                calls.append(("report", {
                    "request_id": current, "reviews": [{**review, "references": []}],
                }))
            if index and mode == "unknown_then_corrected":
                calls.append(
                    (
                        "report",
                        {"request_id": current, "content": "Review", "references": ["m:unknown"]},
                    )
                )
            if mode=="recipient_denied" and not index:
                calls.append(("inform", {"receiver":GDA, "content":"Investigation update."}))
            return [*calls, ("report", {"request_id":current,"reviews":[review]}),WAIT]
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
        if mode in {"attempt_override", "forged_producer", "unknown_then_corrected", "ungrounded_then_corrected"}:
            assert any(e.get("name") == "report" and e["actor"] == HVA and e["outcome"] == "REJECTED" for e in log)
        reviews = list(formal_reports(tx, CASE))
        assert [row["request_id"] for row in reviews] == requests and len(set(requests)) == 2
        assert {row["sender"] for row in reviews} == {HVA}
        assert [row["message_id"] for row in reviews] == reports
        assert all(
            row["reviews"][0]["references"][0].split("@")[0] == fact
            for row, fact in zip(reviews, (SECOND, FACT), strict=True)
        )
        assert (reports[0] in dict(delivered_messages(tx, CASE, owner))) == (mode != "recipient_denied")
        assert (reports[1] in dict(delivered_messages(tx, CASE, owner)))
        assert not tx.relations(CASE)
        [finish, *_] = [e for e in log if e["kind"] == "action" and (
            e["name"] == "finish" or e["name"] == "propose_result" and e["outcome"] == "REJECTED"
        )]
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
async def test_rca_checks_each_selected_mechanism_with_confirmed_reports(
    tmp_path,
    monkeypatch,
    second_outcome,
):
    result, finish, _, reviews = await run_pair(tmp_path, monkeypatch, mode=second_outcome)
    if second_outcome in {"SUPPORTED", "ungrounded_then_corrected"}:
        assert result.status == CaseStatus.COMPLETED
        assert tuple(r["message_id"] for r in reviews) == result.diagnosis_result.proposal.report_refs
        assert len(result.diagnosis_result.proposal.reports_by_target) == 2
        assert finish["outcome"] == "ACCEPTED"
    else:
        assert result.status == CaseStatus.STOPPED and not result.diagnosis_result
        assert finish["outcome"] == "REJECTED", finish
