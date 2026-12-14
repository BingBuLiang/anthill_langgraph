"""GDA saves and selects immutable Results through the real SDK, Host and on-disk journal."""

import json

import httpx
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
)

from anthill.case.records import CaseStatus, OutputSpec
from anthill.infrastructure.diagnosis_trace import recover_diagnosis_trace
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

S1, S2 = "symptom-1", "symptom-2"
ROUTE = {"fault_reason": "missing static route", "destination": "192.0.2.10"}
PORT = {"fault_reason": "interface IP error", "fault_port": "Eth4"}
SCORING = OutputSpec(
    format="LINE_RECORDS", delimiter=";", fields=("fault-node", "destination-IP", "fault-reason"),
    alternate_field_sets=(("fault-node", "fault-port", "fault-reason"),),
    fault_reasons_by_locator={
        "destination-IP": (ROUTE["fault_reason"],), "fault-port": (PORT["fault_reason"],),
    },
)


def _save(target, symptom=S1, *outputs):
    return "save_diagnosis", {
        "hypothesis": target,
        "summary": "The closed state blocks the operation.",
        "locations": [{
            "object": "local forwarding state", "fault_kind": "OPERATIONAL", "sources": [FACT],
            **({"outputs": outputs} if outputs else {}),
        }],
        "explains": [{"symptom": symptom, "reason": "The operation requires an open service."}],
    }


def _request(target):
    args = {"receiver": HVA, "content": "Verify independently.", "targets": [target]}
    return [("request", args), WAIT]


def _saved(row, missing=()):
    assert row["outcome"] == "EXECUTED" and row["status"] == "SAVED", row
    assert row["result"].startswith("result:") and row["guidance"]
    assert row["unexplained_symptoms"] == list(missing)
    return row["result"]


async def _run(store, monkeypatch, investigate, **kwargs):
    """The first review is shared setup. Each later verification needs a fresh REQUEST."""
    targets, reviews, menus = [], [], []
    turn, target = 0, None

    def respond(ctx):
        nonlocal turn, target
        menu = menus[-1]
        assert "propose_result" not in menu
        events = [e["message"] for e in ctx["events"] if "message" in e]
        if ctx["capability"] == HVA:
            assert not {"save_diagnosis", "finish"} & menu
            if requests := [m for m in events if m["primitive"] == "REQUEST"]:
                [target] = requests[0]["targets"]
                return [INSPECT]
            [request] = ctx["inbound"]
            return [("report", {"request_id": request, "reviews": [{
                "target_ref": target, "coverage": "FULL_MECHANISM",
                "verdict": "SUPPORTED", "reason": "The required service was closed.",
                "references": [FACT],
            }]}), WAIT]

        assert ctx["capability"] == GDA and {"save_diagnosis", "finish"} <= menu
        turn += 1
        view = ctx["workbench"]
        rows = view["feedback"]
        reviews.extend(m["message_id"] for m in events if m["primitive"] == "REPORT")
        if turn == 1:
            append_observation(store)
            return [("record_hypotheses", {"hypotheses": [
                {"mechanism": mechanism, "fault_targets": ["EXAMPLE"]}
                for mechanism in ("Local forwarding is closed.", "The egress port is closed.")
            ]}), INSPECT]
        if turn == 2:
            targets.extend(rows[0]["result"]["hypotheses"])
            return _request(targets[0])
        assert reviews
        return investigate(turn, view, targets)

    result, _ = await diagnose(store, monkeypatch, respond, menus=menus, **kwargs)
    return result, reviews


@pytest.mark.parametrize("separate", [False, True])
async def test_save_investigate_correct_and_finish_two_diagnoses(tmp_path, monkeypatch, separate):
    store = SQLiteDomainStore(tmp_path / "multi.db")
    saved = []
    question = "Destination 192.0.2.10 is unreachable from EXAMPLE."
    if separate:
        question += " Destination 192.0.2.11 is unreachable from EXAMPLE."
    other = S2 if separate else S1

    def investigate(turn, view, targets):
        row = view["feedback"][0]
        if turn == 3:
            return [_save(targets[0], S1, {"fault_reason": ROUTE["fault_reason"]})]
        if turn == 4:
            assert row["reason_code"] == "CTBENCH_ANSWER_FIELDS", row
            assert row["detail"][0]["field_path"] == "locations[0].outputs[0].destination"
            return [_save(targets[0], S1, ROUTE, {**ROUTE, "destination": "192.0.2.12"})]
        if turn == 5:
            saved.append(_saved(row, [S2] if separate else []))
            assert row["explained_symptoms"] == [S1]
            if separate:
                return [("finish", {"results": saved})]
            return [_save(targets[1], other, PORT)]  # No qualifying report for the second RCA.
        if turn == 6:
            if separate:
                assert row["reason_code"] == "RCA_UNEXPLAINED_SYMPTOMS", row
                assert row["result"]["errors"][0]["unexplained_symptoms"] == [S2]
            else:
                assert row["reason_code"] == "RCA_INDEPENDENT_HVA_REPORT_REQUIRED", row
            return _request(targets[1])
        if turn == 7:
            return [_save(targets[1], other, {**PORT, "fault_reason": "unlisted"})]
        if turn == 8:
            assert row["reason_code"] == "CTBENCH_ANSWER_FIELDS", row
            assert row["detail"][0]["field_path"] == "locations[0].outputs[0].fault_reason"
            assert [r["result_ref"] for r in view["submitted_results"]] == saved
            return [_save(targets[1], other, PORT)]
        assert turn == 9
        saved.append(_saved(row))
        assert [r["result_ref"] for r in view["submitted_results"]] == saved
        return [("finish", {"results": saved})]

    result, reviews = await _run(
        store, monkeypatch, investigate, question=question, output_spec=SCORING,
    )
    assert result.status == CaseStatus.COMPLETED
    assert result.diagnostic_decision == "complete"
    proposal = result.diagnosis_result.proposal
    assert len(set(reviews)) == len(proposal.selected_hypotheses) == 2
    assert proposal.report_refs == tuple(reviews)
    assert proposal.explained_symptoms == ((S1, S2) if separate else (S1,))
    assert [item.location_index for item in proposal.output_selections] == [0, 0, 1]
    assert result.rendered_answer == (
        "EXAMPLE;192.0.2.10;missing static route\n"
        "EXAMPLE;192.0.2.12;missing static route\n"
        "EXAMPLE;Eth4;interface IP error"
    )
    events = [e for e in result.diagnosis_trace if e["kind"] == "result_proposed"]
    assert [e["ref"] for e in events] == saved
    assert [e["proposal"]["reports"] for e in events] == [[r] for r in reviews]
    assert all(e["source_identity"] for e in events)


async def test_same_turn_finish_rejected_without_rolling_back_save(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "turn.db")
    saved = []

    def investigate(turn, view, targets):
        if turn == 3:
            return [_save(targets[0]), ("finish", {"results": ["result:not-yet-delivered"]})]
        if turn == 4:
            success, rejection = view["feedback"]
            saved.append(_saved(success))
            assert rejection["reason_code"] == "RESULT_FEEDBACK_PENDING"
            assert view["diagnostic_coverage"][0]["result_ref"] == saved[0]
            with store.transaction(write=False) as tx:
                assert tx.get(CASE).status == CaseStatus.RUNNING
            return [_save(targets[0]), ("finish", {"results": saved})]
        assert turn == 5
        repeated, rejection = view["feedback"]
        assert repeated["status"] == "UNCHANGED" and repeated["result"] == saved[0]
        assert rejection["reason_code"] == "RESULT_FEEDBACK_PENDING"
        return [("finish", {"results": saved})]

    result, _ = await _run(store, monkeypatch, investigate)
    assert result.status == CaseStatus.COMPLETED
    assert [e["ref"] for e in result.diagnosis_trace if e["kind"] == "result_proposed"] == saved


async def test_stale_result_requires_independent_recheck_and_new_save(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "stale.db")
    saved = []

    def investigate(turn, view, targets):
        row = view["feedback"][0]
        if turn == 3:
            return [_save(targets[0])]
        if turn == 4:
            saved.append(_saved(row))
            edit = {"ref": targets[0], "mechanism": "A local lock blocks access."}
            return [("revise_hypothesis", edit)]
        if turn == 5:
            [current] = row["result"]["hypotheses"]
            assert current == targets[0].rsplit("@", 1)[0] + "@2"
            targets.append(current)
            return [("finish", {"results": saved, "note": "The old conclusion should apply."})]
        if turn == 6:
            assert row["outcome"] == "REJECTED"
            issue = row["result"]["errors"][0]
            assert issue["result"] == saved[0] and "save_diagnosis" in issue["guidance"]
            return [_save(targets[-1])]
        if turn == 7:
            assert row["reason_code"] == "RCA_INDEPENDENT_HVA_REPORT_REQUIRED", row
            assert row["detail"][0]["field_path"] == "reports"
            return _request(targets[-1])
        if turn == 8:
            return [_save(targets[-1])]
        assert turn == 9
        saved.append(_saved(row))
        assert saved[0] != saved[1]
        return [("finish", {"results": [saved[1]]})]

    result, reviews = await _run(store, monkeypatch, investigate)
    assert result.status == CaseStatus.COMPLETED
    assert len(reviews) == 2 and result.diagnosis_result.proposal.report_refs == (reviews[1],)
    entries = [e for e in result.diagnosis_trace if e["kind"] == "result_proposed"]
    assert [e["ref"] for e in entries] == saved
    assert [e["proposal"]["reports"] for e in entries] == [[r] for r in reviews]


async def test_rejected_second_save_then_provider_error_preserves_only_first(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "interrupted.db")
    saved = []
    mock = httpx.MockTransport.handle_async_request

    async def fail_after_rejection(transport, request):
        if saved:
            return httpx.Response(503, json={"error": {"message": "offline failure"}})
        return await mock(transport, request)

    monkeypatch.setattr(httpx.MockTransport, "handle_async_request", fail_after_rejection)

    def investigate(turn, view, targets):
        if turn == 3:
            return [_save(targets[0], S1, ROUTE)]
        assert turn == 4
        saved.append(_saved(view["feedback"][0]))
        return [_save(targets[1], S1, PORT)]  # No independent review of this second mechanism.

    result, reviews = await _run(store, monkeypatch, investigate, output_spec=SCORING)
    assert result.termination["reason_code"] == "PROVIDER_ERROR"
    assert result.diagnostic_decision is None and result.diagnosis_result is None
    assert "EXAMPLE;192.0.2.10" not in (result.rendered_answer or "")
    snapshot = recover_diagnosis_trace(SQLiteDomainStore(store.path, read_only=True), CASE)
    assert snapshot["diagnosis_result"] is None
    assert snapshot["investigation_snapshot"] == result.investigation_snapshot
    [interrupted] = result.investigation_snapshot["saved_results"]
    assert interrupted["result_ref"] == saved[0]
    assert interrupted["status"] == "SAVED_NOT_ADMITTED"
    [first] = [e for e in snapshot["events"] if e["kind"] == "result_proposed"]
    assert first["ref"] == saved[0] and first["source_identity"]
    assert first["proposal"]["reports"] == reviews
    assert first["proposal"]["summary"] == interrupted["summary"]
    attempts = [
        e for e in snapshot["events"] if e["kind"] == "action" and e["name"] == "save_diagnosis"
    ]
    assert [e["outcome"] for e in attempts] == ["EXECUTED", "REJECTED"]
    assert attempts[1]["reason_code"] == "RCA_INDEPENDENT_HVA_REPORT_REQUIRED"
    assert not any(e["kind"] == "finished" for e in snapshot["events"])


async def test_unavailable_source_and_withdrawn_result(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "withdrawn.db")
    saved = []

    def investigate(turn, view, targets):
        row = view["feedback"][0]
        if turn == 3:
            name, args = _save(targets[0])
            args["locations"][0]["sources"] = ["ev:absent:state"]
            return [(name, args)]
        if turn == 4:
            assert row["outcome"] == "REJECTED"
            assert row["detail"][0]["field_path"] == "locations[0].sources[0]"
            issue = row["result"]["errors"][0]
            assert issue["field"] == "locations[0].sources[0]" and issue["guidance"]
            assert "propose_result" not in json.dumps(row)
            assert not view.get("submitted_results")
            return [_save(targets[0])]
        if turn == 5:
            saved.append(_saved(row))
            with store.transaction() as tx:
                tx.mark_evidence_invalid(CASE, FACT, "source withdrawn")
            return [("finish", {"results": saved})]
        if turn == 6:
            assert row["outcome"] == "REJECTED" and saved[0] in json.dumps(row)
            return [("save_diagnosis", {"kind": "ABSTAIN", "reason": "The source was withdrawn."})]
        assert turn == 7
        saved.append(row["result"])
        return [("finish", {"results": [saved[1]]})]

    result, _ = await _run(store, monkeypatch, investigate)
    assert result.status == CaseStatus.ABSTAINED
    assert not result.diagnosis_result.evidence_ids
    history = [e for e in result.diagnosis_trace if e["kind"] == "result_proposed"]
    assert [e["ref"] for e in history] == saved
    assert [e["proposal"]["kind"] for e in history] == ["CONCLUDE", "ABSTAIN"]
