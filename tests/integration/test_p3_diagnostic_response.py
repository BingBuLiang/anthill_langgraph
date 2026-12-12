"""Formal terminal decisions through OpenAI SDK MockTransport and SQLite."""

import json
from asyncio import CancelledError
from contextlib import contextmanager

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


async def test_joint_attribution_can_remain_partial(tmp_path, monkeypatch):
    material_ref = None

    def provider(request):
        nonlocal material_ref
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        payload = json.loads(wire["messages"][-1]["content"])
        if not payload.get("evidence_working_set"):
            return tools_reply("observe", {
                "device": "CE", "operation": "READ_DEVICE_CONFIG",
                "args": {"section": "bgp"}, "purpose": "Read the peer and policy together.",
            })
        [hypothesis] = payload["context_pack"].get("epistemic_state", {}).get("hypotheses", ()) or [None]
        if hypothesis is None:
            window = next(row for row in payload["evidence_working_set"] if
                          "neighbor 192.0.2.6 route-map FROM-ISP in" in row["text"] and
                          "route-map FROM-ISP deny 5" in row["text"])
            material_ref = window["evidence_ref"]
            return tools_reply("hypothesize", {"hypotheses": [{
                "mechanism": "The interaction of the CE import binding and the applied deny entry filters the route.",
                "rationale": "Either configuration element alone is insufficient to identify the fault.",
                "fault_targets": ["CE"],
            }]})
        return reply(request, {
            "decision": "partial",
            "summary": "The peer uses FROM-ISP and the policy contains the matching deny entry.",
            "basis": [material_ref], "hypotheses": [hypothesis["version_ref"]],
            "unresolved": ["Whether the two configuration elements jointly explain the incident."],
            "limitations": ["The current evidence does not justify selecting one main configuration anchor."],
        })

    result, store = await run_case(tmp_path, monkeypatch, provider)
    assert result.diagnostic_decision == "partial"
    assert len(result.diagnosis_result.proposal.hypothesis_bindings) == 1
    assert not result.diagnosis_result.anchor_bindings
    persisted = recover_diagnosis_trace(store, result.case_id)
    assert persisted["diagnosis_result"]["proposal"]["limitations"] == [
        "The current evidence does not justify selecting one main configuration anchor.",
    ]


@pytest.mark.parametrize("timing", ["undelivered", "after_gate", "evidence_after_gate", "scope_after_gate"])
async def test_complete_cannot_bypass_authoritative_refutation(tmp_path, monkeypatch, timing):
    """C07 through two real Assignments and the existing SQLite authority fences."""
    from anthill.case.orchestration import turn_admission, verification_runner
    from anthill.contracts.enums import BudgetResource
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
        if report is not None and report.conclusion == "REFUTED" and timing != "undelivered":
            delayed = worker, report, interruption
        else:
            commit(worker, report, interruption)

    def after_gate(*args, **kwargs):
        nonlocal delayed
        candidate, issue = admit(*args, **kwargs)
        if candidate and candidate.diagnostic_decision == "complete" and delayed:
            work, delayed = delayed, None
            if timing == "after_gate":
                commit(*work)
            else:
                session = work[0].runner.session
                case_id = session.case.case_id
                with session.store.transaction() as tx:
                    _, ledger = tx.budget(case_id, "VERIFICATION")
                    collected["budget_before_conflict"] = dict(ledger.used)
                    if timing == "evidence_after_gate":
                        [evidence_ref] = candidate.evidence_versions
                        tx.mark_evidence_invalid(case_id, evidence_ref, "C07 controlled concurrent invalidation")
                        collected["invalidated"] = evidence_ref
                    else:
                        scope = tx.scope(case_id)
                        successor = scope.model_copy(update={"revision": scope.revision + 1})
                        tx.replace_scope(successor, scope.revision)
                        collected["scope_revision"] = successor.revision
        return candidate, issue

    def withhold(feedback, *args, **kwargs):
        payload = compact(feedback, *args, **kwargs)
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
            if (feedback := payload.get("feedback") or {}).get("status") == "SUPPORTED":
                collected["support"] = feedback["report_ref"]
            return tools_reply("respond", {
                "decision": "complete", "summary": "The import policy denies the incoming route.",
                "selected": [{
                    "hypothesis": collected["hypothesis"], "reports": [collected["support"]],
                    "anchor": {
                        "device": "CE", "object": "FROM-ISP", "entry": "route-map FROM-ISP deny 5",
                        "fault_kind": "INCORRECT",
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
    if timing == "scope_after_gate":
        assert result.diagnostic_decision is None and result.status.value == "FAILED"
        assert any(row["reason"] == "DIAGNOSIS_READ_SCOPE_CHANGED"
                   for row in events(result, "diagnosis_turn_rejected"))
        assert gda_turn == 5  # The stale retry was blocked before MockTransport dispatch.
    else:
        assert result.diagnostic_decision == "abstain", result.rendered_answer
        assert collected["rejection"] == {
            "undelivered": "RCA_CONTESTED_MECHANISM",
            "after_gate": "DECISION_REPORT_OR_COGNITION_AUTHORITY_CHANGED",
            "evidence_after_gate": "REASONING_CONTEXT_CHANGED",
        }[timing]
    supported = [row for row in events(result, "verification_report") if row["conclusion"] == "SUPPORTED"]
    refutations = [row for row in events(result, "verification_report") if row["conclusion"] == "REFUTED"]
    assert len(supported) == 1 and len(events(result, "verification_started")) == 2
    if timing in {"undelivered", "after_gate"}:
        [refuted] = refutations
        assert refuted["report_ref"] not in {
            row["report_ref"] for row in events(result, "verification_report_delivered")
        }
        if timing == "undelivered":
            assert supported[0]["reviewed_report_refs"] == [refuted["report_ref"]]
    else:
        assert not refutations
        with store.transaction(write=False) as tx:
            _, ledger = tx.budget(result.case_id, "VERIFICATION")
            before = collected["budget_before_conflict"]
            if timing == "scope_after_gate":
                assert tx.scope(result.case_id).revision == collected["scope_revision"]
                assert ledger.used == before
            else:
                assert tx.invalidations(result.case_id, collected["invalidated"])
                for resource in (BudgetResource.NETWORK_READ, BudgetResource.MODEL_RAW_BYTES,
                                 BudgetResource.EVIDENCE_ACCESS):
                    assert ledger.used.get(resource, 0) == before.get(resource, 0)
                # The only additional call was the Agent's independent abstain request.
                assert ledger.used[BudgetResource.LLM_CALL] == before[BudgetResource.LLM_CALL] + 1
            decisions = [row["payload"]["diagnostic_decision"] for row in tx.diagnosis_events(result.case_id)
                         if row["kind"] == "diagnosis_turn" and row["payload"].get("diagnostic_decision")]
            assert decisions == ([] if timing == "scope_after_gate" else ["abstain"])
    recovered = recover_diagnosis_trace(store, result.case_id)
    assert recovered["diagnostic_decision"] == (None if timing == "scope_after_gate" else "abstain")


@pytest.mark.parametrize(("mode", "code"), [
    ("budget", "LLM_CALL_BUDGET_EXHAUSTED"),
    ("network_knowledge", "INVESTIGATION_BUDGET_EXHAUSTED"),
    ("no_progress", "NO_PROGRESS"),
    ("role", "GDA_ROLE_CALL_LIMIT"),
    ("provider", "MODEL_AUTHENTICATION_FAILED"),
    ("mechanical", "DIAGNOSIS_ADMISSION_RETRY_EXHAUSTED"),
])
async def test_execution_end_without_formal_response(tmp_path, monkeypatch, mode, code):
    import httpx

    from anthill.case.orchestration.progress import ProgressAndStallTracker
    from anthill.case.orchestration.session import DiagnosisSession
    from anthill.contracts.enums import BudgetResource
    from anthill.infrastructure.agent_backends.structured_openai import OpenAIStructuredModel

    if mode == "no_progress":
        monkeypatch.setattr(ProgressAndStallTracker, "required_stop", lambda _: "NO_PROGRESS")
    if mode == "network_knowledge":
        start = DiagnosisSession.start

        def start_with_pivots_spent(session):
            start(session)
            resource = BudgetResource.SCOPE_PIVOT
            quota = {resource: session.budget.available(resource)}
            session.budget.reserve("p3-test-pivots", quota)
            session.budget.commit("p3-test-pivots", quota)
            session.trace.append("p3_test_scope_pivots_spent", {}, commit=session.persist_budget)

        monkeypatch.setattr(DiagnosisSession, "start", start_with_pivots_spent)
    if mode == "role":
        monkeypatch.setattr(OpenAIStructuredModel, "role_call_limit", lambda _, role: (
            0 if role == "diagnosis.general" else None
        ), raising=False)

    def provider(request):
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        if mode == "provider":
            return httpx.Response(401, json={"error": {"message": "Controlled SDK failure."}})
        if mode in {"no_progress", "network_knowledge", "mechanical"}:
            return tools_reply("respond", {
                "decision": "partial", "summary": "The cause is unknown.", "unresolved": ["Cause."],
            })
        return completion(content="No tool call.")

    quotas = {
        "budget": {BudgetResource.LLM_CALL: 2},
        "network_knowledge": {resource: 0 for resource in (
            BudgetResource.NETWORK_READ, BudgetResource.SCOPE_PIVOT, BudgetResource.EVIDENCE_ACCESS,
        )},
    }.get(mode)
    result, store = await run_case(tmp_path, monkeypatch, provider, quotas=quotas)
    assert result.diagnosis_result is None and result.diagnostic_decision is None
    assert result.status.value == ("FAILED" if mode == "provider" else "STOPPED")
    if mode in {"network_knowledge", "no_progress"}:
        assert result.termination["trigger"] == code
        assert result.termination["terminal_response"] == "rejected"
        code = "DIAGNOSIS_ADMISSION_RETRY_EXHAUSTED"
    assert result.termination["stop_code"] == code
    assert "supporting_spans" not in result.investigation_snapshot
    recovered = recover_diagnosis_trace(store, result.case_id)
    assert recovered["diagnostic_decision"] is None
    assert recovered["execution_status"] == result.status.value
    assert recovered["termination"]["stop_code"] == code


async def test_connection_failure_preserves_terminal_rejection(tmp_path, monkeypatch):
    import httpx

    from anthill.case.orchestration.progress import ProgressAndStallTracker

    monkeypatch.setattr(ProgressAndStallTracker, "required_stop", lambda _: "NO_PROGRESS")
    seen = []

    def provider(request):
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        seen.append(json.loads(wire["messages"][-1]["content"]))
        if not seen[-1].get("settlement", {}).get("correction_turn"):
            return tools_reply("respond", {
                "decision": "partial", "summary": "Unresolved.", "unresolved": ["Cause."],
            })
        raise httpx.ConnectError("offline transport interruption", request=request)

    result, store = await run_case(tmp_path, monkeypatch, provider)
    assert len(seen) >= 2
    assert seen[-1]["admission_feedback"]["available_responses"] == ["partial", "abstain"]
    assert result.diagnostic_decision is None
    for stop in (result.termination, recover_diagnosis_trace(store, result.case_id)["termination"]):
        assert stop["trigger"] == "NO_PROGRESS"
        assert stop["stop_code"] == "APIConnectionError"
        assert stop["interaction_error"] == "PARTIAL_SUBSTANTIVE_BASIS_REQUIRED"
        assert stop["terminal_action"] == "PARTIAL"
        assert stop["terminal_response"] == "rejected"


@pytest.mark.parametrize("owners", [("HOST",), ("INVESTIGATION",), ("AGENT", "HOST")])
async def test_admission_charges_only_mechanical_errors(tmp_path, monkeypatch, owners):
    from anthill.case.orchestration import turn_admission

    original = turn_admission.admit_response
    attempts = []

    def reject(projector, turn, **kwargs):
        if turn.action.kind == "ABSTAIN":
            return original(projector, turn, **kwargs)
        failures = [{"field": "basis", "code": "FIXTURE_" + owner, "message": owner,
                     "responsibility": owner, "blocked": True} for owner in owners]
        return None, {"stage": "HOST_ADMISSION", "reason": "Controlled rejection",
                      "code": failures[0]["code"], "errors": failures, "committed": False}

    monkeypatch.setattr(turn_admission, "admit_response", reject)

    def provider(request):
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        attempts.append(json.loads(wire["messages"][-1]["content"]))
        if len(attempts) > (3 if "AGENT" in owners else 6):
            return tools_reply("respond", ABSTAIN)
        return tools_reply("respond", {
            "decision": "partial", "summary": "Unresolved.", "unresolved": ["Cause."],
        })

    result, _ = await run_case(tmp_path, monkeypatch, provider)
    assert result.diagnostic_decision == "abstain"
    counts = [row for row in events(result, "diagnosis_correction") if "detail" in row]
    if "HOST" in owners:
        assert "cannot resolve" in attempts[1]["admission_feedback"]["resubmission"]
    if "AGENT" in owners:
        assert [row["consecutive_rejections"] for row in counts] == [1, 2, 3]
        assert counts[-1]["repeated"]
        assert attempts[-1]["final_turn"]
    else:
        assert [row["consecutive_rejections"] for row in counts] == [0] * 6
        assert all("observe" in row["available_tools"] and not row["final_turn"] for row in attempts)
