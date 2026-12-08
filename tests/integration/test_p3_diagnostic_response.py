"""Formal terminal decisions through OpenAI SDK MockTransport and SQLite."""

from asyncio import CancelledError
from contextlib import contextmanager
import json

import pytest
from test_p4_a_1_vertical_slices import inspect_stdout
from test_runtime_p01 import SCOPING, completion, events, run_case, tools_reply

from anthill.case.diagnosis_graph_export import load_snapshot
from anthill.case.diagnosis_trace import recover_diagnosis_trace
from anthill.case.orchestration import finalizer
from anthill.case.orchestration.turn_admission import TurnAdmissionService
from anthill.case.sqlite_store import DomainTransaction, SQLiteDomainStore


def reply(request, decision):
    wire = json.loads(request.content)
    if "tools" not in wire:
        return completion(content=SCOPING)
    respond = next(tool["function"] for tool in wire["tools"] if tool["function"]["name"] == "respond")
    branches = {row["properties"]["decision"]["const"] for row in respond["parameters"]["oneOf"]}
    assert branches == {"complete", "partial", "abstain"}
    return tools_reply("respond", decision)


ABSTAIN = {"decision": "abstain", "summary": "The available sources establish no diagnosis."}


@pytest.mark.parametrize("mode", ["normal", "rollback", "lost_receipt", "unknown", "duplicate", "presenter", "stop_audit", "cancel"])
async def test_formal_abstain_commit_and_recovery(tmp_path, monkeypatch, mode):
    committed = False
    lost = False
    unavailable = False
    append = DomainTransaction.append_diagnosis_event
    complete = DomainTransaction.complete
    transaction = SQLiteDomainStore.transaction
    review = TurnAdmissionService.review_native_decision

    def inject_commit(tx, *args, **kwargs):
        nonlocal committed
        if mode == "cancel":
            raise CancelledError
        complete(tx, *args, **kwargs)
        if mode == "rollback":
            raise RuntimeError("injected rollback after response write")
        committed = True

    @contextmanager
    def inject_transaction(store, *, write=True):
        nonlocal lost, unavailable
        if not write and lost and mode == "unknown" and not unavailable:
            unavailable = True
            raise OSError("injected unavailable verification read")
        with transaction(store, write=write) as tx:
            yield tx
        if write and committed and not lost and mode in {"lost_receipt", "unknown"}:
            lost = True
            raise OSError("injected lost commit acknowledgement")

    def duplicate(service, *args, **kwargs):
        result = review(service, *args, **kwargs)
        assert result is None and review(service, *args, **kwargs) is None
        return result

    def fail_presenter(*args):
        raise RuntimeError("injected Presenter error")

    def inject_audit(tx, case_id, sequence, event):
        if mode == "stop_audit" and event["kind"] == "diagnosis_stopped":
            raise OSError("injected failure writing post-commit stop event")
        return append(tx, case_id, sequence, event)

    monkeypatch.setattr(DomainTransaction, "complete", inject_commit)
    monkeypatch.setattr(DomainTransaction, "append_diagnosis_event", inject_audit)
    monkeypatch.setattr(SQLiteDomainStore, "transaction", inject_transaction)
    if mode == "duplicate":
        monkeypatch.setattr(TurnAdmissionService, "review_native_decision", duplicate)
    if mode == "presenter":
        monkeypatch.setattr(finalizer, "render_diagnosis_result", fail_presenter)

    if mode == "cancel":
        with pytest.raises(CancelledError):
            await run_case(tmp_path, monkeypatch, lambda request: reply(request, ABSTAIN))
        store = SQLiteDomainStore(tmp_path / "p01.db", read_only=True)
    elif mode == "unknown":
        with pytest.raises(Exception, match="DIAGNOSIS_COMMIT_UNCONFIRMED"):
            await run_case(tmp_path, monkeypatch, lambda request: reply(request, ABSTAIN))
        store = SQLiteDomainStore(tmp_path / "p01.db", read_only=True)
    else:
        result, store = await run_case(tmp_path, monkeypatch, lambda request: reply(request, ABSTAIN))
        assert result.diagnostic_decision == (None if mode == "rollback" else "abstain")
        if mode == "presenter":
            assert result.presentation_error and result.rendered_answer is None
        if mode == "rollback":
            assert result.status.value == "FAILED"

    recovered = recover_diagnosis_trace(store, "case:p01")
    formal = [row for row in recovered["events"] if row["kind"] == "diagnosis_turn"
              and row["payload"].get("diagnostic_decision")]
    if mode in {"rollback", "cancel"}:
        assert not formal and recovered["diagnosis_result"] is None
        assert recovered["execution_status"] == ("FAILED" if mode == "rollback" else "STOPPED")
        if mode == "cancel":
            assert recovered["termination"]["stop_code"] == "CANCELLED"
    else:
        [record] = formal
        assert recovered["diagnostic_decision"] == "abstain"
        assert recovered["rendered_answer"] == ABSTAIN["summary"]
        assert recovered["diagnosis_result"]["action_identity"] == [
            record["payload"]["invocation"], record["payload"]["tool_call_id"],
        ]
        if mode in {"unknown", "stop_audit"}:
            assert not any(row["kind"] == "diagnosis_stopped" for row in recovered["events"])
            assert recovered["termination"]["terminal_response"] == "accepted"
            assert load_snapshot(store.path, "case:p01")["diagnostic_decision"] == "abstain"


async def test_partial_without_hypothesis_has_authoritative_span(tmp_path, monkeypatch):
    def provider(request):
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        payload = json.loads(wire["messages"][-1]["content"])
        if not payload.get("evidence_working_set"):
            return tools_reply("observe", {
                "device": "CE", "operation": "READ_DEVICE_CONFIG",
                "args": {"section": "bgp"}, "purpose": "Inspect the BGP configuration.",
            })
        material = next(row for row in payload["evidence_working_set"] if "route-map FROM-ISP deny 5" in row["text"])
        return reply(request, {
            "decision": "partial", "summary": "FROM-ISP contains deny sequence 5.",
            "basis": [material["evidence_ref"]],
            "unresolved": ["The sequence's role in the reported missing route remains unverified."],
            "limitations": ["Only the local configuration has been examined."],
        })

    result, store = await run_case(tmp_path, monkeypatch, provider)
    assert result.status.value == "COMPLETED"
    assert result.diagnostic_decision == "partial"
    assert not result.diagnosis_result.proposal.selected_hypotheses
    [basis] = result.diagnosis_result.basis_bindings
    assert basis.reference.startswith("span:")
    assert basis.sources[0].span.span_id == basis.reference
    assert not events(result, "verification_assignment")
    recovered = recover_diagnosis_trace(store, result.case_id)
    assert recovered["diagnosis_result"] == result.diagnosis_result.model_dump(mode="json")
    assert recovered["rendered_answer"] == result.rendered_answer


@pytest.mark.parametrize("timing", ["undelivered", "after_gate"])
async def test_complete_cannot_bypass_authoritative_refutation(tmp_path, monkeypatch, timing):
    """C07 through two real Assignments, including an interrupted handoff or delayed commit."""
    from anthill.case.orchestration import turn_admission, verification_runner
    from anthill.diagnosis.general_diagnosis import supervisor

    collected = {}
    delayed = None
    gda_turn = 0
    assignments = []
    commit = verification_runner._VerificationAssignmentSession.commit
    admit = turn_admission.admit_response
    compact = supervisor._compact_verification_feedback

    def delay_refutation(worker, report, interruption):
        nonlocal delayed
        if report is not None and report.conclusion == "REFUTED" and timing == "after_gate":
            delayed = worker, report, interruption
        else:
            commit(worker, report, interruption)

    def after_gate(*args, **kwargs):
        nonlocal delayed
        candidate, issue = admit(*args, **kwargs)
        if candidate and candidate.diagnostic_decision == "complete" and delayed:
            work, delayed = delayed, None
            commit(*work)
        return candidate, issue

    def withhold(feedback, *args):
        payload = compact(feedback, *args)
        if isinstance(payload, dict) and payload.get("status") == "REFUTED":
            return {"report_ref": payload["report_ref"]}
        return payload

    monkeypatch.setattr(verification_runner._VerificationAssignmentSession, "commit", delay_refutation)
    monkeypatch.setattr(turn_admission, "admit_response", after_gate)
    monkeypatch.setattr(supervisor, "_compact_verification_feedback", withhold)

    def handle(request):
        nonlocal gda_turn
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        if messages[0]["content"].startswith("# Hypothesis Verification Agent"):
            assignment = payload["goal"]["question"]
            if assignment not in assignments:
                assignments.append(assignment)
            number = assignments.index(assignment)
            refute = number == (0 if timing == "undelivered" else 1)
            material = next((row for row in payload.get("evidence_working_set", ())
                             if "route-map FROM-ISP deny 5" in row["text"]), None)
            if material is None:
                return tools_reply("inspect_evidence", {
                    "request": inspect_stdout(
                        collected["observation"], "route-map FROM-ISP deny 5",
                    )["request"],
                })
            reviewed = [
                row["report_ref"] for row in payload["context"].get("prior_verification_reports", ())
                if row["status"] == "REFUTED"
            ]
            if timing == "undelivered" and not refute:
                assert len(reviewed) == 1
            return tools_reply("report", {
                "status": "REFUTED" if refute else "SUPPORTED",
                "basis_refs": ["receipt:" + material["receipt_id"]],
                "rationale": (
                    "The reviewed policy alone leaves the reported received prefix unconfirmed."
                    if refute else "The inbound peer applies sequence 5 to the prefix carried by P."
                ),
                "reviewed_report_refs": reviewed,
            })
        gda_turn += 1
        pack = payload["context_pack"]
        if gda_turn == 1:
            return tools_reply("observe", {
                "device": "CE", "operation": "READ_DEVICE_CONFIG",
                "args": {"section": "bgp"}, "purpose": "Read the peer and policy binding.",
            })
        if gda_turn == 2:
            window = next(row for row in payload["evidence_working_set"] if "FROM-ISP" in row["text"])
            collected.update(observation=window["observation_id"], span=window["evidence_ref"])
            return tools_reply("hypothesize", {"hypotheses": [{
                "mechanism": "The import policy denies the incoming route.",
                "rationale": "The peer uses the policy with the deny sequence.", "fault_targets": ["CE"],
            }]})
        if gda_turn in {3, 4}:
            [hypothesis] = pack["epistemic_state"]["hypotheses"]
            collected["hypothesis"] = hypothesis["version_ref"]
            if feedback := payload.get("feedback"):
                if feedback.get("status") == "SUPPORTED":
                    collected["support"] = feedback["report_ref"]
            return tools_reply("verify", {
                "target_hypotheses": [hypothesis["version_ref"]], "coverage": "full_mechanism",
                "purpose": "confirm" if gda_turn == 3 else "challenge", "focus_devices": ["CE"],
                "question": f"Independent check {gda_turn} of inbound policy rejection.",
                "rationale": "Resolve whether the configuration explains the reported missing route.",
            })
        if gda_turn == 5:
            if payload["feedback"].get("status") == "SUPPORTED":
                collected["support"] = payload["feedback"]["report_ref"]
            return tools_reply("respond", {
                "decision": "complete", "summary": "The import policy denies the incoming route.",
                "selected": [{
                    "hypothesis": collected["hypothesis"], "reports": [collected["support"]],
                    "anchor": {
                        "device": "CE", "object": "FROM-ISP", "entry": "route-map FROM-ISP deny 5",
                        "evidence": collected["span"],
                    },
                }],
                "basis": [collected["span"]],
                "explained_symptoms": ["The denied route cannot enter the local RIB."],
            })
        assert gda_turn == 6
        collected["rejection"] = payload["admission_feedback"]["code"]
        return tools_reply("respond", ABSTAIN)

    errors = []

    def provider(request):
        try:
            return handle(request)
        except Exception as exc:
            errors.append(exc)
            raise

    result, store = await run_case(tmp_path, monkeypatch, provider)
    if errors:
        raise errors[0]
    assert result.diagnostic_decision == "abstain", result.rendered_answer
    assert collected["rejection"] == (
        "RCA_CONTESTED_MECHANISM" if timing == "undelivered"
        else "DECISION_REPORT_OR_COGNITION_AUTHORITY_CHANGED"
    )
    supported = [row for row in events(result, "verification_report") if row["conclusion"] == "SUPPORTED"]
    [refuted] = [row for row in events(result, "verification_report") if row["conclusion"] == "REFUTED"]
    assert refuted["report_ref"] not in {row["report_ref"] for row in events(result, "verification_report_delivered")}
    assert len(supported) == 1 and len(events(result, "verification_started")) == 2
    if timing == "undelivered":
        assert supported[0]["reviewed_report_refs"] == [refuted["report_ref"]]
    recovered = recover_diagnosis_trace(store, result.case_id)
    assert recovered["diagnostic_decision"] == "abstain"
