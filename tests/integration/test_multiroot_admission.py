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
    proposal,
)

from anthill.case.records import CaseStatus
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

SCP = "diagnosis.scoping"
SECOND = "ev:review:state"


@pytest.mark.parametrize("scenario", ["full", "partial", "borrowed", "swapped"])
async def test_multiroot_admission_leaves_inflight_work_live_on_rejection(
    tmp_path,
    monkeypatch,
    scenario,
):
    store = SQLiteDomainStore(tmp_path / "multiroot.db")
    subjects, requests, evaluations, continuations = [], [], [], []
    turns = Counter()
    preserved = {}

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
        feedback = ctx["workbench"]["feedback"]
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
        if turn == 3:
            return [ask_verifier(1), WAIT]
        if turn == 4:
            assert len(evaluations) == 2
            action, args = proposal(subjects[0], evaluations[:1], second=subjects[1])
            args["selected"][1]["evaluations"] = [
                evaluations[0] if scenario in {"borrowed", "swapped"} else evaluations[1],
            ]
            if scenario == "swapped":
                args["selected"][0]["evaluations"] = evaluations[1:]
            args["selected"][1]["anchors"] = [{**anchor, "evidence": SECOND} for anchor in args["selected"][1]["anchors"]]
            args["basis"] = [FACT, SECOND]
            return [
                ("request", {"receiver": SCP, "content": "Continue another lawful check."}),
                (action, args),
            ]
        if turn == 5:
            assert feedback[-1]["outcome"] == "EXECUTED"
            assert ctx["outbound"] == continuations
            with store.transaction(write=False) as tx:
                preserved["history"] = tx.history(CASE, GDA)
                preserved["request"] = tx.message(CASE, continuations[0])
                preserved["case"] = tx.get(CASE)
            return [
                (
                    "finish",
                    {
                        "content": "Finish only with a separately supported second mechanism.",
                        "references": [feedback[-1]["result"], *evaluations],
                    },
                ),
                WAIT,
            ]
        if turn == 6:
            assert scenario != "full"
            assert feedback[0]["outcome"] == "REJECTED"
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

    result, _ = await diagnose(store, monkeypatch, respond)
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        assert not tx.relations(CASE)
        log = tx.diagnosis_events(CASE)
        assessments = [row for row in log if row["kind"] == "independent_evaluation"]
        assert [row["request_id"] for row in assessments] == requests
        assert [row["evaluation"]["target_ref"] for row in assessments] == subjects
        assert len(set(evaluations)) == 2
        [continued] = [
            row for row in log if row["kind"] == "closed" and row["request_id"] == continuations[0]
        ]
        finish = [row for row in log if row["kind"] == "action" and row["name"] == "finish"]
        if scenario == "full":
            assert result.status == CaseStatus.COMPLETED
            assert [row["outcome"] for row in finish] == ["ACCEPTED"]
            assert result.diagnosis_result.proposal.evaluations_by_hypothesis == {
                target.rsplit("@", 1)[0]: (ref,)
                for target, ref in zip(subjects, evaluations, strict=True)
            }
            assert continued["outcome"] == "CANCELLED"
        else:
            assert result.status == CaseStatus.ABSTAINED
            assert [row["outcome"] for row in finish] == ["REJECTED", "ACCEPTED"]
            assert (
                finish[0]["reason_code"]
                == {
                    "borrowed": "RCA_DUPLICATE_EVALUATION_REFERENCE",
                    "swapped": "RCA_EVALUATION_TARGET_MISMATCH",
                    "partial": "RCA_INDEPENDENT_HVA_EVALUATION_REQUIRED",
                }[scenario]
            )
            assert continued["outcome"] == "REPORTED"
