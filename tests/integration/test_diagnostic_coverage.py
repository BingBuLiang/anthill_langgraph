"""Read the coverage projection from the actual model wire, not from fabricated state."""

from collections import Counter
import json

import pytest
from test_runtime_evaluation import (
    CASE, FACT, GDA, HVA, WAIT, append_observation, diagnose, feedback_from_wire, proposal,
)

from anthill.case.records import CaseStatus
from anthill.host.history import material_delivered
from anthill.infrastructure.agent_backends.structured_openai import OpenAIStructuredModel
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


@pytest.mark.parametrize("workbench", [False, True])
@pytest.mark.parametrize("scenario", [
    "single", "both", "competing", "unverified", "omitted", "same_batch",
    "duplicate", "unacknowledged", "revised", "truncated", "three", "partial", "bad_id", "replacement", "reverse", "late_refutation",
])
async def test_diagnostic_convergence(tmp_path, monkeypatch, workbench, scenario):
    store = SQLiteDomainStore(tmp_path / "coverage.db")
    turns = Counter()
    subjects, reviews, wires, drafts = [], [], [], []
    verified = 3 if scenario == "three" else 2 if scenario in {"both", "competing", "omitted", "revised"} else 1
    selected_count = verified if scenario in {"both", "omitted", "three"} else 1
    candidate_count = 2 if scenario in {"unverified", "partial"} else verified

    def submit(index=0):
        name, args = proposal(subjects[index], reviews[index:index+1])
        args["selected"][0]["anchors"][0]["object"] = f"record {index}"
        if scenario == "competing":
            args["alternative_hypotheses"] = [subjects[1]]
        return name, args

    def finish(ref, count=None):
        return ("finish", {"content": "Close with the supported result.",
                           "references": [*(ref if isinstance(ref, list) else [ref]), *reviews[:count or selected_count]]})

    if scenario == "unacknowledged":
        invoke = OpenAIStructuredModel.invoke

        async def omit_first_advisory_receipt(model, definition, context, tools, bound):
            message, reason, tokens, confirmed, refs = await invoke(model, definition, context, tools, bound)
            if context["capability"] == GDA and turns[GDA] == verified + 3:
                refs = tuple(ref for ref in refs if not ref.startswith("result:"))
            return message, reason, tokens, confirmed, refs

        monkeypatch.setattr(OpenAIStructuredModel, "invoke", omit_first_advisory_receipt)

    def respond(ctx):
        actor = ctx["capability"]
        if not turns[actor]:
            static = json.dumps([wires[-1]["messages"][0], wires[-1]["tools"]]).lower()
            assert not any(token in static for token in ("edge_a ", "vlanif100", "vlanif120", "core_sw_01", "fw_02"))
        turns[actor] += 1
        view = ctx["workbench"]
        feedback = feedback_from_wire(ctx, wires[-1])
        if actor == HVA:
            assert not view.get("diagnostic_hypotheses") and not view.get("diagnostic_coverage")
            index = len(reviews)
            requests = ctx["inbound"]
            if any(event.get("message", {}).get("primitive") == "REQUEST" for event in ctx["events"]):
                return [("inspect_evidence", {"ref": FACT})]
            if feedback[0]["name"] == "inspect_evidence":
                return [("evaluate_independently", {
                    "request_id": requests[0],
                    "evaluation": {
                        "target_ref": subjects[0 if scenario == "late_refutation" else index], "references": [FACT], "coverage": "FULL_MECHANISM",
                        "verdict": "REFUTED" if scenario in {"competing", "late_refutation"} and index else "SUPPORTED",
                        "content": "An independently grounded assessment.",
                    },
                })]
            reviews.append(feedback[0]["result"]["evaluation_ref"])
            return [("report", {
                "request_id": requests[0], "content": "Independent assessment.", "references": reviews[-1:],
            }), WAIT]

        assert actor == GDA
        turn = turns[actor]
        if turn == 1:
            append_observation(store)
            return [
                ("propose_hypotheses", {"hypotheses": [
                    {"mechanism": f"Distinct mechanism {i}.", "rationale": "Candidate.",
                     "fault_targets": ["EXAMPLE"]} for i in range(candidate_count)
                ]}),
                ("inspect_evidence", {"ref": FACT}),
            ]
        if turn == 2:
            subjects.extend(feedback[0]["result"]["hypotheses"])
            assert len(subjects) == candidate_count
        if scenario in {"same_batch", "unacknowledged", "reverse", "duplicate"} and turn == verified + 4:
            rejection = next(item for item in feedback if item["name"] == "finish")
            assert rejection["outcome"] == "REJECTED", feedback
            assert rejection["reason_code"] == "RESULT_FEEDBACK_PENDING"
            [notice] = view["diagnostic_coverage"]
            pending = next((item["result"] for item in feedback if item["name"] == "propose_result"), drafts[0])
            assert notice["result_ref"] == pending
            with store.transaction(write=False) as tx:
                if scenario in {"duplicate", "reverse"}:
                    assert pending == drafts[0] and len(view["submitted_results"]) == 1
                else:
                    assert pending not in material_delivered(tx, CASE, GDA)
                assert tx.get(CASE).status == CaseStatus.RUNNING
            return [finish(drafts[0])]
        if scenario == "revised" and turn == verified + 4:
            [subject] = feedback[0]["result"]["hypotheses"]
            original = subjects[1]
            subjects[1] = subject
            assert subject == original.rsplit("@", 1)[0] + "@2"
            assert not view.get("diagnostic_coverage")
            entries = {row["version_ref"]: row for row in view["diagnostic_hypotheses"]}
            assert set(entries) == set(subjects)
            assert entries[subjects[0]]["in_current_result"]
            assert not entries[subject]["in_current_result"] and not entries[subject]["evaluations"]
            return [finish(drafts[0])]
        if scenario == "truncated" and turn == verified + 4:
            assert not view.get("diagnostic_coverage")
            assert any(event.get("system", {}).get("reason_code") == "OUTPUT_TRUNCATED" for event in ctx["events"])
            return [finish(drafts[0])]
        visible = {row["version_ref"]: row for row in view["diagnostic_hypotheses"]}
        assert set(visible) == set(subjects)
        if turn == 2:
            assert all(not row["evaluations"] and not row["in_current_result"] for row in visible.values())
        if 2 <= turn <= verified + 1:
            return [("request", {
                "receiver": HVA, "content": "Independently check the mechanism.",
                "references": [subjects[turn - 2]],
            }), WAIT]
        if turn == verified + 2:
            # The currently arriving REPORT has not been confirmed on this input.
            assert not visible[subjects[verified - 1]]["evaluations"]
            return [submit()]
        if turn == verified + 3:
            drafts.append(feedback[0]["result"])
            [notice] = view["diagnostic_coverage"]
            assert notice["result_ref"] == drafts[0] and notice["kind"] == "CONCLUDE"
            draft_count = 1
            assert [row["hypothesis"] for row in notice["selected"]] == subjects[:draft_count]
            assert notice["selected"][0]["anchors"][0]["device"] == "EXAMPLE"
            assert set(notice["not_selected"]) == set(subjects[draft_count:])
            assert [r["result_ref"] for r in view["submitted_results"]] == drafts
            for i, subject in enumerate(subjects):
                row = visible[subject]
                assert row["in_current_result"] == (i < draft_count)
                assert row["evaluations"] == ([{
                    "ref": reviews[i], "coverage": "FULL_MECHANISM",
                    "verdict": "REFUTED" if scenario == "competing" and i else "SUPPORTED",
                    "applicable": True,
                }] if i < verified else [])
            if scenario == "same_batch":
                name, args = submit()
                args["selected"][0]["anchors"][0]["object"] = "a revised result anchor"
                return [(name, args), finish(drafts[0])]
            if scenario == "duplicate":
                return [submit(), finish(drafts[0])]
            if scenario == "reverse":
                return [finish(drafts[0]), submit()]
            if scenario == "late_refutation":
                return [("request", {"receiver": HVA, "content": "Check contrary evidence.",
                                     "references": subjects}), WAIT]
            if scenario == "bad_id":
                return [finish("result:unknown")]
            if scenario == "partial":
                return [proposal(subjects[1], ["v:unknown"])]
            if scenario in {"both", "three"}:
                return [submit(1)]
            if scenario == "revised":
                return [("revise_hypothesis", {"ref": subjects[1], "mechanism": "A materially revised mechanism."})]
            if scenario not in {"omitted", "replacement"}:
                return [finish(drafts[0])]
            name, args = submit()
            args["summary"] = "Revised finding."
            return [(name, args)]
        if scenario == "late_refutation":
            if turn == verified + 4:
                assert len(reviews) == 2 and ctx["events"][0]["message"]["primitive"] == "REPORT"
                return [finish(drafts[0])]
            if turn > verified + 5:
                return [WAIT]
            assert feedback[0]["reason_code"] == "RCA_CONTESTED_MECHANISM"
            assert feedback[0]["detail"][0]["result_ref"] == drafts[0]
            assert feedback[0]["detail"][0]["repair"] == "reasoning"
            return [WAIT]
        if scenario == "bad_id":
            assert feedback[0]["detail"][0]["field_path"] == "references[0]"
            assert feedback[0]["detail"][0]["repair"] == "FINISH"
            return [finish(drafts[0])]
        if scenario == "partial" and turn == verified + 4:
            assert feedback[0]["reason_code"] == "RCA_EVALUATION_NOT_CITED_OR_DELIVERED"
            assert len(view["submitted_results"]) == 1
            return [("propose_result", {"kind": "PARTIAL", "basis": [FACT],
                     "summary": "One finding remains.", "unresolved": ["Second investigation failed."]})]
        [notice] = view["diagnostic_coverage"]
        drafts.append(feedback[0]["result"])
        assert notice["result_ref"] == drafts[-1]
        assert len(set(drafts)) == len(view["submitted_results"]) == len(drafts)
        if scenario == "replacement":
            return [finish(drafts[-1])]
        if scenario == "omitted":
            return [submit(1)] if len(drafts) == 2 else [finish(drafts[1:])]
        if scenario == "partial":
            assert view["submitted_results"][-1]["unresolved"] == ["Second investigation failed."]
            return [finish(drafts)]
        assert set(notice["not_selected"]) == set(subjects[len(drafts):])
        return [submit(len(drafts))] if len(drafts) < selected_count else [finish(drafts)]

    def wire_reply(ctx, payload):
        if (scenario == "truncated" and ctx["capability"] == GDA
                and turns[GDA] == verified + 3):
            payload["choices"][0]["finish_reason"] = "length"

    result, _ = await diagnose(
        store, monkeypatch, respond, submitted=wires, workbench_enabled=workbench, wire_reply=wire_reply,
    )
    if scenario == "late_refutation":
        assert result.status == CaseStatus.STOPPED and result.diagnosis_result is None
        with store.transaction(write=False) as tx:
            events = tx.diagnosis_events(CASE)
            assert [row["ref"] for row in events if row["kind"] == "result_proposed"] == drafts
            assert any(row.get("reason_code") == "RCA_CONTESTED_MECHANISM" for row in events)
        return
    assert result.status == CaseStatus.COMPLETED
    assert len(result.diagnosis_result.proposal.selected_hypotheses) == selected_count
    if scenario == "partial":
        assert result.diagnostic_decision == "partial" and result.diagnosis_result.proposal.anchors
    if scenario == "replacement":
        assert result.diagnosis_result.proposal.summary == "Revised finding."
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
        finish_rows = [row for row in log if row["kind"] == "action" and row["name"] == "finish"]
        expected = ["REJECTED", "ACCEPTED"] if scenario in {"same_batch", "unacknowledged", "reverse", "duplicate", "bad_id"} else ["ACCEPTED"]
        assert [row["outcome"] for row in finish_rows] == expected
        if scenario == "duplicate":
            assert turns[GDA] == verified + 4
        if scenario in {"same_batch", "duplicate"}:
            if scenario == "same_batch":
                assert turns[GDA] == verified + 4
            assert [row["name"] for row in tx.actions(CASE, finish_rows[0]["turn"])] == [
                "propose_result", "finish",
            ]
