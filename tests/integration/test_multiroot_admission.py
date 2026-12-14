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

from anthill.host.report_authority import formal_reports
from anthill.case.decision import candidate_for
from anthill.case.records import CaseStatus
from anthill.host.history import delivered_messages
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

SCP = "diagnosis.scoping"
SECOND = "ev:review:state"


@pytest.mark.parametrize(("scenario", "workbench"), [
    pytest.param(scenario, wb, id=f"{scenario}-{'workbench' if wb else 'native'}")
    for scenario in ("full", "partial", "borrowed", "swapped", "stale-second", "stale-after-partial")
    for wb in (True, False)
] + [pytest.param("revised-second", False, id="revised-second-native")])
async def test_multiroot_admission_leaves_inflight_work_live_on_rejection(
    tmp_path,
    monkeypatch,
    scenario,
    workbench,
):
    store = SQLiteDomainStore(tmp_path / "multiroot.db")
    invalid_at_finish = scenario in {"stale-second", "stale-after-partial"}
    retained_partial = scenario == "stale-after-partial"
    revised_at_finish = scenario == "revised-second"
    subjects, requests, continuations = [], [], []
    turns = Counter()
    preserved = {}
    wires, reports = [], []

    def ask_verifier(index):
        return "request", {
            "receiver": HVA,
            "content": "Check the exact finding.",
            "targets": [subjects[index]],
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
                assert message["targets"] == [subjects[index]]
                assert ctx["inbound"] == requests[-1:]
                return [("inspect_evidence", {"ref": (FACT, SECOND)[index]})]
            index = len(requests) - 1
            if feedback[0]["name"] == "inspect_evidence":
                return [
                    (
                        "report",
                        {
                            "request_id": requests[-1],
                            "reviews": [{
                                "target_ref": subjects[index],
                                "verdict": "SUPPORTED",
                                "coverage": "PARTIAL"
                                if scenario in {"partial", "borrowed"} and index
                                else "FULL_MECHANISM",
                                "references": [(FACT, SECOND)[index]],
                                "reason": "The observed state supports the stated extent.",
                            }],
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
            assert report["request_id"] == requests[-1] and report["reviews"][0]["target_ref"] == subjects[len(reports)]
            reports.append(report["message_id"])
            # This request is closed, but the SDK has not yet acknowledged this wire.
            with store.transaction(write=False) as tx:
                assert requests[-1] not in tx.relations(CASE)
                assert reports[-1] not in dict(delivered_messages(tx, CASE, GDA))
        if turn == 3:
            return [ask_verifier(1), WAIT]
        if turn == 4:
            assert len(reports) == 2
            reviews = reports[::-1] if scenario == "swapped" else reports
            first = proposal(subjects[0], reviews[:1])
            if retained_partial:
                first = "propose_result", {
                    "kind": "PARTIAL", "summary": "The first local condition is known.",
                    "basis": [FACT], "hypotheses": [subjects[0]],
                    "unresolved": ["The other root still needs confirmation."],
                }
            second = proposal(subjects[1], reviews[:1] if scenario == "borrowed" else reviews[1:])
            second[1]["selected"][0]["locations"][0]["references"] = [SECOND]
            second[1]["basis"] = [SECOND]
            return [("request", {"receiver": SCP, "content": "Continue another lawful check."}), first, second]
        if turn == 5:
            assert ctx["outbound"] == continuations
            saved = [row["result"] for row in feedback if row["name"] == "propose_result" and "result" in row]
            expected_saved = 2 if invalid_at_finish or revised_at_finish else {"swapped": 0, "full": 2}.get(scenario, 1)
            assert len(saved) == expected_saved
            for notice in ctx["workbench"].get("diagnostic_coverage", []):
                assert notice["open_requests"] == continuations
            with store.transaction(write=False) as tx:
                for ref, subject in zip(saved, subjects[:len(saved)], strict=True):
                    draft = candidate_for(tx, CASE, ref)
                    assert draft["actor"] == GDA
                    if draft["proposal"]["kind"] == "PARTIAL":
                        assert draft["proposal"]["hypotheses"] == [subject]
                    else:
                        assert draft["proposal"]["selected"][0]["hypothesis"] == subject
                assert all((ref in dict(delivered_messages(tx, CASE, GDA))) for ref in reports)
                assert tx.get(CASE).status == CaseStatus.RUNNING
                assert tx.get(CASE).diagnosis_result is None
                preserved["history"] = tx.history(CASE, GDA)
                preserved["request"] = tx.message(CASE, continuations[0])
                preserved["case"] = tx.get(CASE)
                preserved["saved"] = saved
                preserved["proposals"] = [candidate_for(tx, CASE, ref) for ref in saved]
            if revised_at_finish:
                return [("revise_hypothesis", {
                    "ref": subjects[1],
                    "mechanism": "The second observed state is an effect of a different restriction.",
                })]
            if invalid_at_finish:
                with store.transaction() as tx:
                    tx.mark_evidence_invalid(CASE, SECOND, "No longer applicable.")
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
        if revised_at_finish:
            if turn == 6:
                [revision] = feedback
                assert revision["outcome"] == "EXECUTED"
                [revised] = revision["result"]["hypotheses"]
                assert revised == subjects[1].rsplit("@", 1)[0] + "@2"
                return [("finish", {
                    "content": "Try both prior Results after revising the second mechanism.",
                    "references": preserved["saved"],
                }), WAIT]
            if turn == 7:
                assert feedback[0]["reason_code"] == "HYPOTHESIS_VERSION_NOT_CURRENT_OR_DELIVERED"
                assert feedback[0]["detail"][0]["result_ref"] == preserved["saved"][1]
                with store.transaction(write=False) as tx:
                    assert tx.get(CASE).status == CaseStatus.RUNNING
                    assert tx.get(CASE).diagnosis_result is None
                    assert [candidate_for(tx, CASE, ref) for ref in preserved["saved"]] == (
                        preserved["proposals"]
                    )
                    assert not any(e["kind"] == "finished" for e in tx.diagnosis_events(CASE))
                preserved["rejected_without_commit"] = True
            return [WAIT]
        if turn == 6:
            assert scenario != "full"
            if invalid_at_finish:
                assert feedback[0]["reason_code"] == "EVIDENCE_NOT_FOUND"
                assert feedback[0]["detail"][0]["result_ref"] == preserved["saved"][1]
            else:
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
                assert all(candidate_for(tx, CASE, ref) for ref in preserved["saved"])
            if invalid_at_finish:
                return [("finish", {
                    "content": "Select just the remaining applicable Result.",
                    "references": preserved["saved"][:1],
                })]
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
        if revised_at_finish:
            assert preserved["rejected_without_commit"]
            assert tx.get(CASE).diagnosis_result is result.diagnosis_result is None
            assert [candidate_for(tx, CASE, ref) for ref in preserved["saved"]] == preserved["proposals"]
            assert not any(e["kind"] == "finished" for e in tx.diagnosis_events(CASE))
            return
        assert not tx.relations(CASE)
        assert tx.get(CASE).diagnosis_result == result.diagnosis_result
        log = tx.diagnosis_events(CASE)
        assessments = list(formal_reports(tx, CASE))
        assert [row["request_id"] for row in assessments] == requests
        assert [row["reviews"][0]["target_ref"] for row in assessments] == subjects
        assert [row["message_id"] for row in assessments] == reports
        assert [row["reviews"][0]["coverage"] for row in assessments] == [
            "FULL_MECHANISM",
            "PARTIAL" if scenario in {"partial", "borrowed"} else "FULL_MECHANISM",
        ]
        assert all(row["reviews"][0]["verdict"] == "SUPPORTED" for row in assessments)
        assert {row["sender"] for row in assessments} == {HVA}
        assert len(set(reports)) == len(set(subjects)) == 2
        confirmed = dict(delivered_messages(tx, CASE, GDA))
        for request, report, target in zip(requests, reports, subjects, strict=True):
            message = tx.message(CASE, report)
            assert message["request_id"] == request and message["receiver"] == GDA
            assert confirmed[report] == [target] == [r["target_ref"] for r in message["reviews"]]
            assert report in confirmed
        admitted = result.diagnosis_result.proposal
        [continued] = [
            row for row in log if row["kind"] == "closed" and row["request_id"] == continuations[0]
        ]
        finish = [row for row in log if row["kind"] == "action" and row["name"] == "finish"]
        if scenario == "full":
            assert admitted.locations_by_target == {
                pin.rsplit("@", 1)[0]: (i,) for i, pin in enumerate(subjects)
            }
            assert len(admitted.locations) == 2
            assert len(result.diagnosis_result.source_bindings) == 2
            assert result.status == CaseStatus.COMPLETED
            assert [row["outcome"] for row in finish] == ["ACCEPTED"]
            bound = {f"{row.ref}@{row.version}" for row in admitted.hypothesis_bindings}
            assert bound == set(subjects)
            assert set(admitted.selected_hypotheses) == {pin.rsplit("@", 1)[0] for pin in subjects}
            assert admitted.report_refs == tuple(reports)
            assert admitted.reports_by_target == {
                target: (ref,)
                for target, ref in zip(subjects, reports, strict=True)
            }
            assert continued["outcome"] == "CANCELLED"
        elif invalid_at_finish:
            assert [row["outcome"] for row in finish] == ["REJECTED", "ACCEPTED"]
            assert all(candidate_for(tx, CASE, ref) for ref in preserved["saved"])
            assert admitted.selected_hypotheses == (subjects[0].rsplit("@", 1)[0],)
            assert len(admitted.locations) == (0 if retained_partial else 1)
            assert admitted.decision.value == ("PARTIAL" if retained_partial else "CONCLUDE")
        else:
            assert result.status == CaseStatus.ABSTAINED
            assert not admitted.selected_hypotheses and not admitted.hypothesis_bindings
            assert not admitted.report_refs and not admitted.reports_by_target
            assert [row["outcome"] for row in finish] == ["REJECTED", "ACCEPTED"]
            assert (
                next(row["reason_code"] for row in log if row.get("name") == "propose_result" and row.get("outcome") == "REJECTED")
                == {
                    "borrowed": "RCA_REPORT_TARGET_MISMATCH",
                    "swapped": "RCA_REPORT_TARGET_MISMATCH",
                    "partial": "RCA_INDEPENDENT_HVA_REPORT_REQUIRED",
                }[scenario]
            )
            assert continued["outcome"] == "REPORTED"
