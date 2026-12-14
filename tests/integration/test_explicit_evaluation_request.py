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

from anthill.case.records import CaseStatus
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


@pytest.mark.parametrize("capacity", [None, 1])
async def test_same_target_reviews_bind_and_close_only_the_named_request(tmp_path, monkeypatch, capacity):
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
                        "Review the exact mechanism.", "Check alternative explanations.",
                    )
                ] + [WAIT]
            if n == 3:
                # Both reports may arrive in the same invocation. Only R1's
                # delivered evaluation is adopted in the Result.
                return [proposal(target, [refs[1]])]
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
        evaluation = {
            "target_ref": target,
            "coverage": "FULL_MECHANISM",
            "verdict": "SUPPORTED",
            "references": [FACT],
            "content": "The observed state supports the mechanism.",
        }

        def report(request_id, ref):
            return "report", {
                "request_id": request_id,
                "content": "Review complete.",
                "references": [ref],
            }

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
                return [INSPECT, ("evaluate_independently", {
                    "request_id": unseen, "evaluation": evaluation,
                })]
            return [INSPECT]
        if n == 2:
            if capacity == 1:
                assert feedback[-1]["reason_code"] == "EVALUATION_REQUEST_NOT_DELIVERED"
                [second] = ctx["events"]
                requests.append(second["message"]["message_id"])
            assert len(set(requests)) == 2 and ctx["inbound"] == requests
            with store.transaction(write=False) as tx:
                assert not any(e["kind"] == "independent_evaluation" for e in tx.diagnosis_events(CASE))
            return [
                ("evaluate_independently", evaluation),
                ("evaluate_independently", {"request_id": requests[1], "evaluation": evaluation}),
                ("evaluate_independently", {"request_id": requests[0], "evaluation": evaluation}),
            ]
        if n == 3:
            rejected, first, second = feedback
            assert rejected["outcome"] == "REJECTED"
            assert first["outcome"] == second["outcome"] == "EXECUTED"
            refs.extend(item["result"]["evaluation_ref"] for item in (first, second))
            return [report(requests[0], refs[0])]
        assert n == 4
        assert feedback[0]["reason_code"] == "REPORT_EVALUATION_PROVENANCE"
        with store.transaction(write=False) as tx:
            assert tx.relations(CASE) == {ref: (GDA, HVA) for ref in requests}
            assert tx.get(CASE).status == CaseStatus.RUNNING
            committed = [
                row for row in tx.diagnosis_events(CASE) if row["kind"] == "independent_evaluation"
            ]
            assert [(row["request_id"], row["ref"]) for row in committed] == list(
                zip(reversed(requests), refs, strict=True)
            )
            assert not any(row["kind"] == "closed" for row in tx.diagnosis_events(CASE))
        return [
            report(requests[0], refs[1]),
            ("evaluate_independently", {"request_id": requests[0], "evaluation": evaluation}),
            report(requests[1], refs[0]),
            WAIT,
        ]

    result, _ = await diagnose(store, monkeypatch, respond, inbox_capacity=capacity)
    assert result.status == CaseStatus.COMPLETED
    assert result.diagnosis_result.proposal.evaluation_refs == (refs[1],)
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
        closed = [row for row in events if row["kind"] == "closed"]
        assert [row["request_id"] for row in closed] == requests
        assert all(row["outcome"] == "REPORTED" for row in closed)
        assert [tx.message(CASE, row["message_id"])["references"] for row in closed] == [
            [refs[1]],
            [refs[0]],
        ]
        assert [e["ref"] for e in events if e["kind"] == "independent_evaluation"] == refs
        actions = [e for e in events if e["kind"] == "action" and e["name"] == "evaluate_independently"]
        assert actions[-1]["reason_code"] == "EVALUATION_REQUIRES_FORMAL_REQUEST"
        assert not tx.relations(CASE)
