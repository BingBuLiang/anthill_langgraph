"""Same-target reviews must bind explicitly to separate trusted REQUEST identities."""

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
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


@pytest.mark.parametrize("capacity", [None, 1])
async def test_same_target_reviews_bind_and_close_only_the_named_request(
    tmp_path, monkeypatch, capacity
):
    store = SQLiteDomainStore(tmp_path / "exact-request.db")
    turns = Counter()
    requests, refs = [], []
    target = None

    def respond(ctx):
        nonlocal target
        actor = ctx["capability"]
        turns[actor] += 1
        n = turns[actor]
        feedback = ctx["workbench"]["feedback"]
        if actor == GDA:
            if n == 1:
                append_observation(store)
                return [
                    (
                        "propose_hypotheses",
                        {
                            "hypotheses": [
                                {
                                    "mechanism": "The recorded state blocks the operation.",
                                    "rationale": "An independently checkable state is available.",
                                    "fault_targets": ["EXAMPLE"],
                                }
                            ]
                        },
                    ),
                    INSPECT,
                ]
            if n == 2:
                (target,) = feedback[0]["result"]["hypotheses"]
                return [
                    (
                        "request",
                        {
                            "receiver": HVA,
                            "content": content,
                            "references": [target],
                        },
                    )
                    for content in (
                        "Review the exact mechanism.",
                        "Check alternative explanations.",
                    )
                ] + [WAIT]
            if n == 3:
                refs.extend(
                    event["message"]["message_id"] for event in ctx["events"] if "message" in event
                )
                return [proposal(target, [refs[0]])]
            assert n == 4
            return [
                (
                    "finish",
                    {
                        "content": "Conclude using the verified finding.",
                        "references": [feedback[0]["result"]],
                    },
                )
            ]

        assert actor == HVA
        review = {
            "target_ref": target,
            "coverage": "FULL_MECHANISM",
            "verdict": "SUPPORTED",
            "references": [FACT],
            "reason": "The observed state supports the mechanism.",
        }

        def report(request_id):
            return "report", {"request_id": request_id, "reviews": [review]}

        if n == 1:
            incoming = [event["message"] for event in ctx["events"]]
            assert len(incoming) == (capacity or 2)
            assert all(row["references"] == [target] for row in incoming)
            requests.extend(row["message_id"] for row in incoming)
            assert ctx["inbound"] == requests
            if capacity == 1:
                # The fixture knows the withheld ID; seeing the same target does not deliver it.
                with store.transaction(write=False) as tx:
                    [unseen] = set(tx.relations(CASE)) - set(requests)
                return [INSPECT, report(unseen)]
            return [INSPECT]
        if n == 2:
            if capacity == 1:
                assert feedback[-1]["reason_code"] == "REQUEST_NOT_DELIVERED"
                [second] = ctx["events"]
                requests.append(second["message"]["message_id"])
            assert len(set(requests)) == 2 and ctx["inbound"] == requests
            with store.transaction(write=False) as tx:
                assert not list(formal_reports(tx, CASE))
            return [
                ("report", {"reviews": [review]}),
                report(requests[0]),
                report(requests[0]),
                report(requests[1]),
                WAIT,
            ]
        return [WAIT]

    result, _ = await diagnose(store, monkeypatch, respond, inbox_capacity=capacity)
    assert result.status == CaseStatus.COMPLETED
    assert result.diagnosis_result.proposal.report_refs == (refs[0],)
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
        closed = [row for row in events if row["kind"] == "closed"]
        assert [row["request_id"] for row in closed] == requests
        assert all(row["outcome"] == "REPORTED" for row in closed)
        assert [
            tx.message(CASE, row["message_id"])["reviews"][0]["target_ref"] for row in closed
        ] == [target] * 2
        assert [e["message_id"] for e in formal_reports(tx, CASE)] == [
            e["message_id"] for e in closed
        ]
        actions = [e for e in events if e["kind"] == "action" and e["name"] == "report"]
        assert actions[-4]["outcome"] == "REJECTED"
        assert actions[-2]["reason_code"] == "REQUEST_CLOSED"
        assert not tx.relations(CASE)


@pytest.mark.parametrize("workbench", [False, True])
async def test_one_report_distinct_targets_and_long_reason(tmp_path, monkeypatch, workbench):
    import json

    from anthill.case.results import propose_result
    from anthill.contracts.errors import ContractViolation
    from test_runtime_evaluation import feedback_from_wire

    store = SQLiteDomainStore(tmp_path / "multi.db")
    wires, targets = [], []
    turns = Counter()
    reason = "Observed closed state. " + "abcdefghij" * 200

    def respond(ctx):
        actor = ctx["capability"]
        turns[actor] += 1
        n = turns[actor]
        feedback = feedback_from_wire(ctx, wires[-1])
        if actor == GDA:
            if n == 1:
                append_observation(store)
                return [
                    (
                        "propose_hypotheses",
                        {
                            "hypotheses": [
                                {
                                    "mechanism": mechanism,
                                    "rationale": "Check against recorded state.",
                                    "fault_targets": ["EXAMPLE"],
                                }
                                for mechanism in (
                                    "The closed state blocks entry.",
                                    "The state is open.",
                                )
                            ]
                        },
                    ),
                    INSPECT,
                ]
            if n == 2:
                targets.extend(feedback[0]["result"]["hypotheses"])
                return [
                    (
                        "request",
                        {"receiver": HVA, "content": "Verify both.", "references": targets},
                    ),
                    WAIT,
                ]
            assert "evaluations" not in ctx["workbench"]
            assert json.dumps(wires[-1]["messages"]).count(reason) == 1
            if n == 3:
                [message] = [e["message"] for e in ctx["events"] if "message" in e]
                mid = message["message_id"]
                assert [r["target_ref"] for r in message["reviews"]] == targets
                assert "content" not in message
                with store.transaction(write=False) as tx:
                    with pytest.raises(
                        ContractViolation, match="RCA_REPORT_NOT_CITED_OR_DELIVERED"
                    ):
                        propose_result(tx, CASE, GDA, proposal(targets[0], [mid])[1])
                return [("recall", {"target": {"kind": "message", "ref": mid}})]
            if n == 4:
                [recall] = feedback
                assert recall["outcome"] == "EXECUTED"
                assert recall["result"]["in_historical_events"]
                mid = recall["result"]["target"]["ref"]
                return [proposal(targets[1], [mid]), proposal(targets[0], [mid])]
            denied, saved = feedback
            assert denied["reason_code"] == "RCA_CONTESTED_MECHANISM"
            assert saved["outcome"] == "EXECUTED"
            return [
                (
                    "finish",
                    {"content": "Use the supported mechanism.", "references": [saved["result"]]},
                )
            ]
        assert actor == HVA
        if n == 1:
            return [INSPECT]
        [request] = ctx["inbound"]
        first = {
            "target_ref": targets[0],
            "coverage": "FULL_MECHANISM",
            "verdict": "SUPPORTED",
            "reason": reason,
            "references": [FACT],
        }
        second = {
            "target_ref": targets[1],
            "coverage": "PARTIAL",
            "verdict": "REFUTED",
            "reason": "The state is closed.",
            "references": [FACT],
        }

        def report(other):
            return "report", {"request_id": request, "reviews": [first, other]}

        return [report(first), report(second), report({**second, "verdict": "SUPPORTED"}), WAIT]

    result, _ = await diagnose(
        store, monkeypatch, respond, submitted=wires, workbench_enabled=workbench
    )
    assert result.status == CaseStatus.COMPLETED
    with store.transaction(write=False) as tx:
        [msg] = formal_reports(tx, CASE)
        assert result.diagnosis_result.proposal.reports_by_target == {
            targets[0]: (msg["message_id"],)
        }
        assert msg["reviews"][1]["verdict"] == "REFUTED"
        assert [
            e["reason_code"]
            for e in tx.diagnosis_events(CASE)
            if e.get("name") == "report" and e.get("outcome") == "REJECTED"
        ] == [
            "REPORT_DUPLICATE_TARGET",
            "REQUEST_CLOSED",
        ]
