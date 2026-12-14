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
                        "record_hypotheses",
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
                            "targets": [target],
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
                        "note": "Conclude using the verified finding.",
                        "results": [feedback[0]["result"]],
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
            assert all(row["targets"] == [target] for row in incoming)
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
    from anthill.reasoning.result_proposals import SaveDiagnosis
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
                        "record_hypotheses",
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
                        {"receiver": HVA, "content": "Verify both.", "targets": targets},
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
                        action = SaveDiagnosis.model_validate(proposal(targets[0], [mid])[1])
                        propose_result(tx, CASE, GDA, action.terminal())
                return [("recall_context", {"ref": mid})]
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
                    {"note": "Use the supported mechanism.", "results": [saved["result"]]},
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


@pytest.mark.parametrize("workbench", [False, True])
async def test_request_background_and_assignment_are_distinct_on_wire(
    tmp_path, monkeypatch, workbench
):
    from test_interaction_history_completion import historical_messages, recall
    from test_runtime_evaluation import feedback_from_wire
    from anthill.host.history import delivered_messages
    from anthill.host.report_authority import assigned_targets, formal_request

    store = SQLiteDomainStore(tmp_path / "bindings.db")
    turns, wires, hypotheses, ids = Counter(), [], [], []
    claim = None

    def respond(ctx):
        nonlocal claim
        actor = ctx["capability"]
        turns[actor] += 1
        n = turns[actor]
        feedback = feedback_from_wire(ctx, wires[-1])
        schema = next(
            t["function"]["parameters"]
            for t in wires[-1]["tools"]
            if t["function"]["name"] == "request"
        )
        assert ("targets" in schema["properties"]) == (actor == GDA)
        assert set(schema["required"]) == ({"content"} if actor == GDA else {"receiver", "content"})
        if actor == GDA:
            if n == 1:
                append_observation(store)
                return [
                    (
                        "record_hypotheses",
                        {
                            "hypotheses": [
                                {
                                    "mechanism": text,
                                    "rationale": "Compare the recorded state.",
                                    "fault_targets": ["EXAMPLE"],
                                }
                                for text in ("The gate blocks entry.", "The record was stale.")
                            ]
                        },
                    ),
                    INSPECT,
                ]
            if n == 2:
                hypotheses.extend(feedback[0]["result"]["hypotheses"])
                return [
                    (
                        "record_claims",
                        {
                            "claims": [
                                {
                                    "name": "state",
                                    "statement": "The state is closed.",
                                    "sources": [FACT],
                                }
                            ]
                        },
                    )
                ]
            if n == 3:
                [claim] = feedback[0]["result"]["claims"]
                common = {
                    "receiver": HVA,
                    "content": "Check this condition.",
                    "references": [claim],
                }
                a, b = hypotheses
                return [
                    ("request", {**common, "references": [claim, a]}),
                    ("request", {**common, "targets": [a]}),
                    ("request", {**common, "targets": [b]}),
                    ("request", {**common, "targets": [a, b]}),
                    ("request", {**common, "targets": [b, a]}),
                    ("request", {**common, "targets": [a.split("@")[0]]}),
                    ("request", {**common, "targets": [a + "0"]}),
                    ("request", {**common, "targets": [FACT]}),
                    ("request", {**common, "targets": [a], "receiver": "diagnosis.scoping"}),
                    WAIT,
                ]
            return [WAIT]

        assert actor == HVA
        a, b = hypotheses
        if n == 1:
            messages = [e["message"] for e in ctx["events"]]
            ids.extend(msg["message_id"] for msg in messages)
            assert len(set(ids)) == len(ids) == 4
            assert messages[0]["references"] == [claim, a] and "targets" not in messages[0]
            assert [m["targets"] for m in messages[1:]] == [[a], [b], [a, b]]
            assert all(m["references"] == [claim] for m in messages[1:])
            with store.transaction(write=False) as tx:
                assert not assigned_targets(tx, CASE, HVA)
            return [recall(ids[1])]
        if n == 2:
            with store.transaction(write=False) as tx:
                assert assigned_targets(tx, CASE, HVA) == set(hypotheses)
                assert formal_request(tx, CASE, ids[0]) is None
            assert historical_messages(wires[-1])[1] == feedback[0]["result"]["messages"][0]
            assert feedback[0]["result"]["messages"][0]["targets"] == [a]

            def report(i, *targets):
                return "report", {
                    "request_id": ids[i],
                    "reviews": [
                        {
                            "target_ref": t,
                            "verdict": "UNDETERMINED",
                            "coverage": "PARTIAL",
                            "references": [],
                            "reason": "A current observation is unavailable.",
                        }
                        for t in targets
                    ],
                }

            return [
                report(0, a),
                ("report", {"request_id": ids[0], "content": "Background only."}),
                report(1, a, claim),
                report(1, a),
                report(2, b),
                report(3, a),
                report(3, a, b),
                WAIT,
            ]
        return [WAIT]

    await diagnose(store, monkeypatch, respond, workbench_enabled=workbench, submitted=wires)
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        requests = [e for e in tx.diagnosis_events(CASE) if e.get("name") == "request"]
        assert [e["request_id"] for e in requests[:5]] == [*ids, ids[-1]]
        assert requests[4]["reused"]
        assert [e["reason_code"] for e in requests[5:]] == ["REQUEST_TARGET_UNAVAILABLE"] * 3 + [
            "REQUEST_TARGET_ROLE_DENIED"
        ]
        assert set(dict(delivered_messages(tx, CASE, HVA))) == set(ids)
        assert [m["request_id"] for m in formal_reports(tx, CASE)] == ids[1:]
        assert [
            e["reason_code"]
            for e in tx.diagnosis_events(CASE)
            if e.get("name") == "report" and e.get("outcome") == "REJECTED"
        ] == ["REPORT_REQUIRES_FORMAL_REQUEST", "REPORT_TARGET_MISMATCH", "REPORT_REVIEWS_REQUIRED"]
        assert not tx.relations(CASE)


async def test_withheld_assignment_cannot_borrow_background_delivery(tmp_path, monkeypatch):
    from anthill.case import lifecycle
    from anthill.host.history import delivered_messages
    from anthill.host.report_authority import assigned_targets
    from test_interaction_history_completion import historical_messages, recall
    from test_runtime_evaluation import feedback_from_wire

    store = SQLiteDomainStore(tmp_path / "disclosure.db")
    original = lifecycle.runtime_hooks
    wires, turns, ids = [], Counter(), []
    target = None

    def restrict(**kwargs):
        hooks = original(**kwargs)
        resolve = hooks["resolve"]

        def policy(tx, case, actor, ref):
            if actor == HVA and ref == target and turns[HVA] == 1:
                return None
            return resolve(tx, case, actor, ref)

        return {**hooks, "resolve": policy}

    monkeypatch.setattr(lifecycle, "runtime_hooks", restrict)

    def respond(ctx):
        nonlocal target
        actor = ctx["capability"]
        turns[actor] += 1
        n = turns[actor]
        feedback = feedback_from_wire(ctx, wires[-1])
        if actor == GDA:
            if n == 1:
                return [("record_hypotheses", {"hypotheses": [{
                    "mechanism": "An unavailable gate blocks entry.",
                    "rationale": "Check its state.", "fault_targets": ["EXAMPLE"],
                }]})]
            if n == 2:
                [target] = feedback[0]["result"]["hypotheses"]
                return [
                    ("request", {"receiver": HVA, "content": "Context.", "references": [target]}),
                    ("request", {"receiver": HVA, "content": "Private question.", "targets": [target]}),
                    WAIT,
                ]
            return [WAIT]
        if n <= 2:
            [item] = ctx["events"]
            message = item["message"]
            ids.append(message["message_id"])
            if n == 1:
                assert message["references"] == [target]
                return [("report", {"request_id": ids[0], "content": "Ordinary reply."})]
            assert message["targets"] == [] and message["targets_withheld"]
            assert message["body_withheld"] and "content" not in message
            return [recall(ids[1])]
        if n == 3:
            with store.transaction(write=False) as tx:
                shown = dict(delivered_messages(tx, CASE, HVA))
                assert shown[ids[0]] == [target] and shown[ids[1]] == []
                assert not assigned_targets(tx, CASE, HVA)
            assert historical_messages(wires[-1])[-1]["targets"] == []
            assert feedback[0]["result"]["messages"][0]["body_withheld"]
            return [("report", {"request_id": ids[1], "content": "Missing assignment."}),
                    ("report", {"request_id": ids[1], "reviews": [{
                        "target_ref": target, "verdict": "UNDETERMINED", "coverage": "PARTIAL",
                        "references": [], "reason": "No material.",
                    }]}), WAIT]
        return [WAIT]

    await diagnose(store, monkeypatch, respond, inbox_capacity=1, submitted=wires, workbench_enabled=False)
    with store.transaction(write=False) as tx:
        denied = [e for e in tx.diagnosis_events(CASE)
                  if e.get("name") == "report" and e["outcome"] == "REJECTED"]
        assert [e["reason_code"] for e in denied] == ["REPORT_REVIEWS_REQUIRED", "REPORT_REQUEST_NOT_DELIVERED"]
        [detail] = denied[0]["detail"]
        assert detail["targets_withheld"] and target not in str(detail)
        assert not list(formal_reports(tx, CASE))
