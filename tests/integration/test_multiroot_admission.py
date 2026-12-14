"""Two separate independent supports are necessary; rejection cannot end live work."""

from collections import Counter

import pytest
from test_runtime_evaluation import (
    CASE,
    FACT,
    GDA,
    HVA,
    WAIT,
    append_observation,
    diagnose,
    feedback_from_wire,
    proposal,
)

from anthill.case.decision import candidate_for
from anthill.case.records import CaseStatus
from anthill.host.history import delivered_messages
from anthill.host.report_authority import evaluation_delivered
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

SCP = "diagnosis.scoping"
SECOND = "ev:review:state"


@pytest.mark.parametrize("workbench", [True, False], ids=["workbench", "native"])
@pytest.mark.parametrize("scenario", ["full", "partial", "borrowed", "swapped"])
async def test_multiroot_admission_leaves_inflight_work_live_on_rejection(
    tmp_path,
    monkeypatch,
    scenario,
    workbench,
):
    store = SQLiteDomainStore(tmp_path / "multiroot.db")
    subjects, requests, evaluations, continuations = [], [], [], []
    turns = Counter()
    preserved = {}
    wires, reports = [], []

    def ask_verifier(index):
        return "request", {
            "receiver": HVA,
            "content": "Check the exact finding.",
            "references": [subjects[index]],
        }

    def respond(ctx):
        actor = ctx["capability"]
        turns[actor] += 1
        turn = turns[actor]
        feedback = feedback_from_wire(ctx, wires[-1])
        if not workbench:
            assert all("result" not in item for item in ctx["workbench"]["feedback"])
        if actor == HVA:
            incoming = [
                event["message"]
                for event in ctx["events"]
                if event.get("message", {}).get("primitive") == "REQUEST"
            ]
            if incoming:
                [message] = incoming
                requests.append(message["message_id"])
                index = len(requests) - 1
                assert message["sender"] == GDA
                assert message["references"] == [subjects[index]]
                assert ctx["inbound"] == requests[-1:]
                return [("inspect_evidence", {"ref": (FACT, SECOND)[index]})]
            index = len(requests) - 1
            if feedback[0]["name"] == "inspect_evidence":
                return [
                    (
                        "evaluate_independently",
                        {
                            "request_id": requests[-1],
                            "evaluation": {
                                "target_ref": subjects[index],
                                "verdict": "SUPPORTED",
                                "coverage": "PARTIAL"
                                if scenario in {"partial", "borrowed"} and index
                                else "FULL_MECHANISM",
                                "references": [(FACT, SECOND)[index]],
                                "content": "The observed state supports the stated extent.",
                            },
                        },
                    )
                ]
            assert feedback[0]["outcome"] == "EXECUTED", feedback
            evaluations.append(feedback[0]["result"]["evaluation_ref"])
            with store.transaction(write=False) as tx:
                assert tx.relations(CASE)[requests[-1]] == (GDA, HVA)
                assert not evaluation_delivered(tx, CASE, GDA, evaluations[-1])
            return [
                (
                    "report",
                    {
                        "request_id": requests[-1],
                        "content": "The finding is attached.",
                        "references": evaluations[-1:],
                    },
                ),
                WAIT,
            ]

        if actor == SCP:
            delivered = [event["message"] for event in ctx["events"]]
            if turn == 1:
                [initial] = delivered
                assert initial["primitive"] == "REQUEST"
                continuations.append(initial["message_id"])
                return [WAIT]
            [notice] = delivered
            assert notice["primitive"] == "INFORM"
            assert ctx["inbound"] == continuations
            return [
                (
                    "report",
                    {
                        "request_id": continuations[0],
                        "content": "The continuing investigation ran.",
                    },
                ),
                WAIT,
            ]

        assert actor == GDA
        if turn == 1:
            append_observation(store)
            append_observation(store, SECOND)
            return [
                (
                    "propose_hypotheses",
                    {
                        "hypotheses": [
                            {
                                "mechanism": text,
                                "rationale": "An independent candidate.",
                                "fault_targets": ["EXAMPLE"],
                            }
                            for text in (
                                "The first recorded state blocks progress.",
                                "The second recorded state blocks completion.",
                            )
                        ]
                    },
                ),
                ("inspect_evidence", {"ref": FACT}),
                ("inspect_evidence", {"ref": SECOND}),
            ]
        if turn == 2:
            subjects.extend(feedback[0]["result"]["hypotheses"])
            return [ask_verifier(0), WAIT]
        if turn in (3, 4):
            [report] = [event["message"] for event in ctx["events"]]
            assert report["primitive"] == "REPORT" and report["sender"] == HVA
            assert report["request_id"] == requests[-1] and report["references"] == evaluations[-1:]
            reports.append(report["message_id"])
            # This request is closed, but the SDK has not yet acknowledged this wire.
            with store.transaction(write=False) as tx:
                assert requests[-1] not in tx.relations(CASE)
                assert not evaluation_delivered(tx, CASE, GDA, evaluations[-1])
        if turn == 3:
            return [ask_verifier(1), WAIT]
        if turn == 4:
            assert len(evaluations) == 2
            reviews = evaluations[::-1] if scenario == "swapped" else evaluations
            first = proposal(subjects[0], reviews[:1])
            second = proposal(subjects[1], reviews[:1] if scenario == "borrowed" else reviews[1:])
            second[1]["selected"][0]["anchors"][0]["evidence"] = SECOND
            second[1]["basis"] = [SECOND]
            return [("request", {"receiver": SCP, "content": "Continue another lawful check."}), first, second]
        if turn == 5:
            assert ctx["outbound"] == continuations
            saved = [row["result"] for row in feedback if row["name"] == "propose_result" and "result" in row]
            assert len(saved) == {"swapped": 0, "full": 2}.get(scenario, 1)
            for notice in ctx["workbench"].get("diagnostic_coverage", []):
                assert notice["open_requests"] == continuations
            with store.transaction(write=False) as tx:
                for ref, subject in zip(saved, subjects[:len(saved)], strict=True):
                    draft = candidate_for(tx, CASE, ref)
                    assert draft["actor"] == GDA
                    assert draft["proposal"]["selected"][0]["hypothesis"] == subject
                assert all(evaluation_delivered(tx, CASE, GDA, ref) for ref in evaluations)
                assert tx.get(CASE).status == CaseStatus.RUNNING
                assert tx.get(CASE).diagnosis_result is None
                preserved["history"] = tx.history(CASE, GDA)
                preserved["request"] = tx.message(CASE, continuations[0])
                preserved["case"] = tx.get(CASE)
            return [
                (
                    "finish",
                    {
                        "content": "Finish only with a separately supported second mechanism.",
                        # Ask for both Results even if one proposal failed. Selecting
                        # the first valid Result alone would legitimately succeed.
                        "references": saved if len(saved) == 2 else [*saved, "result:missing"],
                    },
                ),
                WAIT,
            ]
        if turn == 6:
            assert scenario != "full"
            assert feedback[0]["reason_code"] == "FINISH_PROPOSAL_REQUIRED"
            index = 0 if scenario == "swapped" else 1
            assert feedback[0]["detail"][0]["field_path"] == f"references[{index}]"
            assert ctx["owner"] == GDA and ctx["outbound"] == continuations
            with store.transaction(write=False) as tx:
                assert tx.get(CASE) == preserved["case"]
                assert tx.relations(CASE) == {continuations[0]: (GDA, SCP)}
                assert tx.message(CASE, continuations[0]) == preserved["request"]
                history = tx.history(CASE, GDA)
                assert history[:-1] == preserved["history"]
                assert history[-1][0]["tool_calls"][0]["function"]["name"] == "finish"
            return [
                ("inform", {"receiver": SCP, "content": "Please continue the existing check."}),
                WAIT,
            ]
        if turn == 7:
            [response] = [event["message"] for event in ctx["events"]]
            assert response["request_id"] == continuations[0]
            assert response["primitive"] == "REPORT"
            return [
                ("propose_result", {"kind": "ABSTAIN", "reason": "The second root is unsupported."})
            ]
        assert turn == 8
        return [
            (
                "finish",
                {
                    "content": "End without a complete diagnosis.",
                    "references": [feedback[0]["result"]],
                },
            )
        ]

    result, _ = await diagnose(
        store, monkeypatch, respond, submitted=wires, workbench_enabled=workbench,
    )
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        assert not tx.relations(CASE)
        assert tx.get(CASE).diagnosis_result == result.diagnosis_result
        log = tx.diagnosis_events(CASE)
        assessments = [row for row in log if row["kind"] == "independent_evaluation"]
        assert [row["request_id"] for row in assessments] == requests
        assert [row["evaluation"]["target_ref"] for row in assessments] == subjects
        assert [row["ref"] for row in assessments] == evaluations
        assert [row["evaluation"]["coverage"] for row in assessments] == [
            "FULL_MECHANISM",
            "PARTIAL" if scenario in {"partial", "borrowed"} else "FULL_MECHANISM",
        ]
        assert all(row["evaluation"]["verdict"] == "SUPPORTED" for row in assessments)
        assert {row["actor"] for row in assessments} == {HVA}
        assert len(set(evaluations)) == len(set(reports)) == len(set(subjects)) == 2
        confirmed = dict(delivered_messages(tx, CASE, GDA))
        for request, report, ref in zip(requests, reports, evaluations, strict=True):
            message = tx.message(CASE, report)
            assert message["request_id"] == request and message["receiver"] == GDA
            assert message["references"] == confirmed[report] == [ref]
            assert evaluation_delivered(tx, CASE, GDA, ref)
        admitted = result.diagnosis_result.proposal
        [continued] = [
            row for row in log if row["kind"] == "closed" and row["request_id"] == continuations[0]
        ]
        finish = [row for row in log if row["kind"] == "action" and row["name"] == "finish"]
        if scenario == "full":
            assert result.status == CaseStatus.COMPLETED
            assert [row["outcome"] for row in finish] == ["ACCEPTED"]
            bound = {f"{row.ref}@{row.version}" for row in admitted.hypothesis_bindings}
            assert bound == set(subjects)
            assert set(admitted.selected_hypotheses) == {pin.rsplit("@", 1)[0] for pin in subjects}
            assert admitted.evaluation_refs == tuple(evaluations)
            assert admitted.evaluations_by_hypothesis == {
                target.rsplit("@", 1)[0]: (ref,)
                for target, ref in zip(subjects, evaluations, strict=True)
            }
            assert continued["outcome"] == "CANCELLED"
        else:
            assert result.status == CaseStatus.ABSTAINED
            assert not admitted.selected_hypotheses and not admitted.hypothesis_bindings
            assert not admitted.evaluation_refs and not admitted.evaluations_by_hypothesis
            assert [row["outcome"] for row in finish] == ["REJECTED", "ACCEPTED"]
            assert (
                next(row["reason_code"] for row in log if row.get("name") == "propose_result" and row.get("outcome") == "REJECTED")
                == {
                    "borrowed": "RCA_EVALUATION_TARGET_MISMATCH",
                    "swapped": "RCA_EVALUATION_TARGET_MISMATCH",
                    "partial": "RCA_INDEPENDENT_HVA_EVALUATION_REQUIRED",
                }[scenario]
            )
            assert continued["outcome"] == "REPORTED"
