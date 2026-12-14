"""Read the coverage projection from the actual model wire, not from fabricated state."""

from collections import Counter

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
    "duplicate", "unacknowledged", "revised", "truncated",
])
async def test_diagnostic_convergence(tmp_path, monkeypatch, workbench, scenario):
    store = SQLiteDomainStore(tmp_path / "coverage.db")
    turns = Counter()
    subjects, reviews, wires, drafts = [], [], [], []
    verified = 1 if scenario in {"single", "unverified", "same_batch", "duplicate", "unacknowledged", "truncated"} else 2
    selected_count = 2 if scenario in {"both", "omitted"} else 1
    candidate_count = 1 if scenario in {"single", "same_batch", "duplicate", "unacknowledged", "truncated"} else 2

    def submit():
        name, args = proposal(subjects[0], reviews[:1], second=subjects[1] if scenario == "both" else None)
        if scenario == "both":
            args["selected"][1]["evaluations"] = reviews[1:]
            args["selected"][1]["anchors"][0] = {
                **args["selected"][1]["anchors"][0], "object": "a different state record",
            }
        if scenario == "competing":
            args["alternative_hypotheses"] = [subjects[1]]
        return name, args

    def finish(ref, count=None):
        return ("finish", {"content": "Close with the supported result.",
                           "references": [ref, *reviews[:count or selected_count]]})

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
                        "target_ref": subjects[index], "references": [FACT], "coverage": "FULL_MECHANISM",
                        "verdict": "REFUTED" if scenario == "competing" and index else "SUPPORTED",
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
        if scenario in {"same_batch", "unacknowledged"} and turn == verified + 4:
            assert feedback[-1]["outcome"] == "REJECTED", feedback
            assert feedback[-1]["reason_code"] == "RESULT_FEEDBACK_PENDING"
            [notice] = view["diagnostic_coverage"]
            pending = feedback[0]["result"] if scenario == "same_batch" else drafts[0]
            assert notice["result_ref"] == pending
            with store.transaction(write=False) as tx:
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
            draft_count = 2 if scenario == "both" else 1
            assert [row["hypothesis"] for row in notice["selected"]] == subjects[:draft_count]
            assert notice["selected"][0]["anchors"][0]["device"] == "EXAMPLE"
            assert notice["not_selected"] == subjects[draft_count:]
            assert "would the expected behavior return?" in notice["guidance"]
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
            if scenario == "revised":
                return [("revise_hypothesis", {"ref": subjects[1], "mechanism": "A materially revised mechanism."})]
            if scenario != "omitted":
                return [finish(drafts[0])]
            name, args = submit()
            args["summary"] += " Reworded only."
            return [(name, args)]
        if turn == verified + 4:
            assert scenario == "omitted"
            drafts.append(feedback[0]["result"])
            assert drafts[1] != drafts[0]
            assert not view.get("diagnostic_coverage")
            name, args = submit()
            args["selected"].append({
                "hypothesis": subjects[1], "evaluations": reviews[1:],
                "anchors": [{**args["selected"][0]["anchors"][0], "object": "a second state record"}],
            })
            args["explained_symptoms"][0]["hypotheses"].append(subjects[1])
            return [(name, args)]
        assert scenario == "omitted" and turn == verified + 5
        [notice] = view["diagnostic_coverage"]
        assert [row["hypothesis"] for row in notice["selected"]] == subjects
        assert notice["not_selected"] == []
        return [finish(notice["result_ref"])]

    def wire_reply(ctx, payload):
        if (scenario == "truncated" and ctx["capability"] == GDA
                and turns[GDA] == verified + 3):
            payload["choices"][0]["finish_reason"] = "length"

    result, _ = await diagnose(
        store, monkeypatch, respond, submitted=wires, workbench_enabled=workbench, wire_reply=wire_reply,
    )
    assert result.status == CaseStatus.COMPLETED
    assert len(result.diagnosis_result.proposal.selected_hypotheses) == selected_count
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
        finish_rows = [row for row in log if row["kind"] == "action" and row["name"] == "finish"]
        expected = ["REJECTED", "ACCEPTED"] if scenario in {"same_batch", "unacknowledged"} else ["ACCEPTED"]
        assert [row["outcome"] for row in finish_rows] == expected
        if scenario == "duplicate":
            assert turns[GDA] == verified + 3
        if scenario in {"same_batch", "duplicate"}:
            if scenario == "same_batch":
                assert turns[GDA] == verified + 4
            assert [row["name"] for row in tx.actions(CASE, finish_rows[0]["turn"])] == [
                "propose_result", "finish",
            ]
