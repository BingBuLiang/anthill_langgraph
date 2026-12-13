"""The protocol record shares actual Case transaction and routing semantics."""

import sqlite3
from pathlib import Path

import pytest
from pydantic import TypeAdapter, ValidationError

from anthill.host.scope import initialize_scope
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.contracts.case import CaseRecord, DiagnosisGoal, TaskContract
from anthill.communication.messages import (
    AgentEndpoint, CommunicationAction, CommunicationEnvelope, ContextStatement,
    HandoffEnvelope, ReportEnvelope, RequestEnvelope, ScopingHandoffPayload,
    ScopingReportPayload, ScopingRequestPayload, VerificationReportPayload,
    VerificationRequestPayload, communication_message_id, root_task_ref,
)
from anthill.contracts.enums import CaseStatus
from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.communication.delivery import confirmed_status_delivery, verify_source_closure

CASE_ID = "case:communication"
GDA = AgentEndpoint(role="diagnosis.general")
HVA = AgentEndpoint(role="diagnosis.verifier")
SCOPING = AgentEndpoint(role="diagnosis.scoping")
OTHER_GDA = HVA
ACTION = CommunicationAction(invocation="diagnosis:1", call_id="call-0")
SECOND = CommunicationAction(invocation="diagnosis:2", call_id="call-0")


@pytest.fixture
def store(tmp_path: Path) -> SQLiteDomainStore:
    store = SQLiteDomainStore(tmp_path / "case.sqlite3")
    for case_id in (CASE_ID, "case:another"):
        task = TaskContract(
            question="Destination is unreachable from CE.",
            goal=DiagnosisGoal.single_symptom("Unreachable."),
            readable_devices=frozenset({"CE"}), revision=3,
        )
        with store.transaction() as tx:
            case = CaseRecord(case_id=case_id, task=task)
            tx.create(case)
            tx.create_scope(initialize_scope(task=task, case_id=case_id, known_topology=("CE",)))
            tx.replace(case.model_copy(update={"status": CaseStatus.RUNNING, "revision": 1}), 0)
    return store


def metadata(primitive, sender, receiver, action=ACTION, *, case=CASE_ID, **values):
    return dict(
        primitive=primitive, sender=sender, receiver=receiver, case_ref=case,
        task_ref=root_task_ref(case, 3), case_revision=1, scope_revision=0,
        message_id=communication_message_id(primitive, case, sender, action),
    ) | values


def handoff(action=ACTION, receiver=GDA, **values):
    return HandoffEnvelope(
        **metadata("HANDOFF", SCOPING, receiver, action, **values),
        payload=ScopingHandoffPayload(
            handoff_readiness="PARTIAL",
            network_context=(ContextStatement(
                statement="Observed a local structure.", epistemic_status="OBSERVED",
                source_refs=("ev:example",),
            ),),
        ),
    )


def test_one_record_reopens_without_confirming_delivery(store):
    accepted = handoff()
    with store.transaction() as tx:
        assert tx.append_communication(accepted, action=ACTION) == accepted
        assert tx.append_communication(accepted, action=ACTION) == accepted
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        assert tx.communication(CASE_ID, accepted.message_id, receiver=GDA) == accepted
        assert tx.communication(CASE_ID, accepted.message_id, receiver=OTHER_GDA) is None
        assert tx.communication("case:another", accepted.message_id, receiver=GDA) is None
        assert tx.diagnosis_events(CASE_ID) == ()
    with sqlite3.connect(store.path) as db:
        assert db.execute("SELECT count(*) FROM communication_envelopes").fetchone() == (1,)


def test_transaction_rollback_including_journal(store):
    accepted = handoff()
    with pytest.raises(RuntimeError), store.transaction() as tx:
        tx.append_communication(accepted, action=ACTION)
        tx.append_diagnosis_event(CASE_ID, 1, {"kind": "test"})
        raise RuntimeError("fail after writing both")
    with store.transaction(write=False) as tx:
        assert tx.communication(CASE_ID, accepted.message_id, receiver=GDA) is None
        assert tx.diagnosis_events(CASE_ID) == ()


def test_action_conflict_and_second_terminal_message_are_rejected(store):
    with store.transaction() as tx:
        tx.append_communication(handoff(), action=ACTION)
    with pytest.raises(ContractViolation, match="ACTION_CONFLICT"), store.transaction() as tx:
        tx.append_communication(handoff(case_revision=999), action=ACTION)
    with pytest.raises(ContractViolation, match="ACTION_ID_MISMATCH"), store.transaction() as tx:
        tx.append_communication(handoff(), action=SECOND)
    with pytest.raises(ContractViolation, match="UNIQUE"), store.transaction() as tx:
        tx.append_communication(handoff(SECOND), action=SECOND)


@pytest.mark.parametrize(("overrides", "code"), [
    ({"task_ref": root_task_ref(CASE_ID, 2)}, "TASK_MISMATCH"),
    ({"case_revision": 2}, "ACCEPTANCE_CONTEXT_CHANGED"),
    ({"scope_revision": 1}, "ACCEPTANCE_CONTEXT_CHANGED"),
])
def test_acceptance_uses_live_case_scope_and_task(store, overrides, code):
    with pytest.raises(ContractViolation, match=code), store.transaction() as tx:
        tx.append_communication(handoff(**overrides), action=ACTION)


@pytest.mark.parametrize("parent", [GDA, HVA])
def test_directed_report_reverses_exact_request_endpoints(store, parent):
    request = RequestEnvelope(
        **metadata("REQUEST", parent, SCOPING, correlation_ref="verification:parent" if parent == HVA else None),
        payload=ScopingRequestPayload(question="Which endpoint was observed?", purpose="Resolve attribution."),
    )
    report = ReportEnvelope(
        **metadata("REPORT", SCOPING, parent, SECOND, correlation_ref=request.message_id),
        payload=ScopingReportPayload(answer_status="PARTIAL"),
    )
    if parent == HVA:
        with pytest.raises(ContractViolation, match="PARENT_REQUEST_MISMATCH"), store.transaction() as tx:
            tx.append_communication(request, action=ACTION)
        return
    wrong_parent = HVA
    with store.transaction() as tx:
        tx.append_communication(request, action=ACTION)
    for bad in (
        report.model_copy(update={"receiver": wrong_parent}),
        report.model_copy(update={"correlation_ref": "not-the-request"}),
        ReportEnvelope(
            **metadata("REPORT", SCOPING, parent, SECOND, case="case:another",
                       correlation_ref=request.message_id), payload=report.payload,
        ),
    ):
        with pytest.raises(ContractViolation, match="REQUEST_MISMATCH"), store.transaction() as tx:
            tx.append_communication(bad, action=SECOND)
    with store.transaction() as tx:
        assert tx.append_communication(report, action=SECOND) == report
        assert tx.communication(CASE_ID, report.message_id, receiver=parent) == report
        assert tx.communication(CASE_ID, report.message_id, receiver=wrong_parent) is None


def test_closed_types_and_illegal_routes():
    wire = handoff().model_dump(mode="json")
    for changed in (
        wire | {"primitive": "STATUS"},
        wire | {"sender": GDA.model_dump()},
        wire | {"correlation_ref": "not-allowed"},
        wire | {"payload": {"handoff_readiness": "SUFFICIENT"}},
        wire | {"payload": wire["payload"] | {"summary": "legacy prose"}},
    ):
        with pytest.raises(ValidationError):
            TypeAdapter(CommunicationEnvelope).validate_python(changed)
    with pytest.raises(ValidationError):
        ContextStatement(statement="  ", epistemic_status="OBSERVED", source_refs=("ev:test",))
    with pytest.raises(ValidationError):
        ContextStatement(statement="Fact", epistemic_status="OBSERVED", source_refs=())
    with pytest.raises(ValidationError):
        RequestEnvelope(
            **metadata("REQUEST", HVA, SCOPING),
            payload=ScopingRequestPayload(question="A?", purpose="smoke test"),
        )


def test_verification_route_retains_formal_evaluation_and_checks_assignment(store):
    goal = VerificationRequestPayload(
        request_ref=metadata("REQUEST", GDA, HVA)["message_id"], case_id=CASE_ID, diagnosis_revision=1,
        question="Does the condition contribute?", purpose="CONFIRM_MECHANISM",
        requested_scope_ref="scope:1", hypothesis_refs=("hyp:test",),
        expected_decision_impact="Verify premise.",
    )
    request = RequestEnvelope(**metadata("REQUEST", GDA, HVA), payload=goal)
    fields = dict(
        request_ref=goal.request_ref, case_id=CASE_ID, assignment_ref="assignment:actual",
        report_ref="REPORT:formal", execution_outcome="PARTIAL", answer="Still unknown.",
        conclusion="PROVISIONAL", reason_codes=(), decision_impact="Keep open",
        agent_reported=True, stop_reason="REPORT", rounds=2, target_version=1,
        limitations=("Only local material observed.",),
    )
    proposal = VerificationReportPayload(**fields)
    report = ReportEnvelope(
        **metadata("REPORT", HVA, GDA, SECOND, correlation_ref=request.message_id), payload=proposal,
    )
    with pytest.raises(ValidationError):
        VerificationReportPayload(**(fields | {"agent_reported": False}))
    with store.transaction() as tx:
        tx.append_communication(request, action=ACTION)
    with pytest.raises(ContractViolation, match="GOAL_MISMATCH"), store.transaction() as tx:
        tx.append_communication(report.model_copy(update={
            "payload": proposal.model_copy(update={"request_ref": "goal:other"}),
        }), action=SECOND)
    with pytest.raises(ContractViolation, match="GOAL_MISMATCH"), store.transaction() as tx:
        tx.append_communication(report, action=SECOND)


async def test_case_sessions_yield_without_permitting_same_role_reentry():
    from anthill.host.loop import run_agent_turns
    from anthill.host.session import RoleSession

    general, verifier = RoleSession(), RoleSession()

    async def verify(index):
        assert index == 0 and general.active and verifier.active
        with pytest.raises(ContractViolation, match="ROLE_ALREADY_ACTIVE"):
            await run_agent_turns(general, diagnose)
        assert general.active
        return "done"

    async def diagnose(index):
        if index == 0:
            assert await run_agent_turns(verifier, verify) == "done"
            assert not verifier.active
            return None
        assert index == 1
        return "complete"

    assert await run_agent_turns(general, diagnose) == "complete"
    assert not general.active and not verifier.active



def test_disclosure_closure_verifies_shared_sources_once_and_denies_gaps_and_cycles():
    def event(ref, *sources):
        return {
            "kind": "verification_report", "payload": {"report_ref": ref},
            "epistemic_commit": {"communication_sources": {"inventory": ref, "communications": sources}},
        }

    journal = [event("root", "one", "two"), event("one", "shared"), event("two", "shared")]
    checked = []
    verify_source_closure("root", [*journal, event("shared")], lambda proof: checked.append(proof.inventory))
    assert checked == ["root", "one", "shared", "two"]
    for incomplete in (journal, [*journal, event("shared", "one")]):
        with pytest.raises(PermissionDenied, match="VERIFICATION_REPORT_DISCLOSURE_UNPROVEN"):
            verify_source_closure("root", incomplete, lambda proof: None)


def test_status_delivery_is_neither_a_report_nor_an_unrecorded_interruption():
    identity = dict(request_ref="request:1", assignment_ref="assignment:1",
                    execution_outcome="PARTIAL", stop_reason="BUDGET_EXHAUSTED")
    feedback = {"primitive": "STATUS", **identity}
    events = [{"kind": "verification_interrupted", "payload": {**feedback, "rounds": 2}}]
    assert confirmed_status_delivery(feedback, events) == identity
    assert confirmed_status_delivery({"status": "UNDETERMINED"}, events) is None
    for change in ({"assignment_ref": "assignment:2"}, {"report_ref": "REPORT:fake"},
                   {"status": "UNDETERMINED"}, {"execution_outcome": "COMPLETED"}):
        with pytest.raises(ContractViolation, match="VERIFICATION_STATUS_MISMATCH"):
            confirmed_status_delivery({**feedback, **change}, events)
    with pytest.raises(ContractViolation, match="VERIFICATION_STATUS_MISMATCH"):
        confirmed_status_delivery(feedback, [{"kind": "verification_report", "payload": feedback}])


def test_repeated_scoping_question_uses_action_identity_not_knowledge_or_text(store):
    from anthill.communication.scoping import require_scoping_replay_identity, scoping_request
    from anthill.contracts.verification import ScopingProposal

    with store.transaction() as tx:
        case = tx.get(CASE_ID)
        proposal = ScopingProposal(question="Which endpoint?", purpose="Clarify attribution.",
                                   focus_devices=("ce", "CE", "DENIED"))
        kwargs = dict(case=case, revision=1, scope_revision=0, sender=GDA, devices={"CE"})
        first = scoping_request(proposal, action=ACTION, **kwargs)
        second = scoping_request(proposal, action=SECOND, **kwargs)
        assert first.payload == second.payload and first.payload.focus_devices == ("CE",)
        assert first.message_id != second.message_id
        assert tx.append_communication(first, action=ACTION) == first
        assert tx.append_communication(second, action=SECOND) == second
        require_scoping_replay_identity(first, first.model_copy(update={"case_revision": 2}))
        with pytest.raises(ContractViolation, match="COMMUNICATION_ACTION_CONFLICT"):
            require_scoping_replay_identity(first, second)


def test_verification_replay_only_considers_the_committed_request(store):
    from anthill.communication.delivery import replay_verification

    pending = {"kind": "verification_requested", "payload": {"request_ref": "request:a"}}
    status = {
        "primitive": "STATUS", "case_id": CASE_ID, "request_ref": "request:a",
        "stop_reason": "BUDGET_EXHAUSTED", "execution_outcome": "BLOCKED",
    }
    with store.transaction() as tx:
        tx.append_diagnosis_event(CASE_ID, 1, pending)
        with pytest.raises(ContractViolation, match="VERIFICATION_ALREADY_DISPATCHED"):
            replay_verification(tx, CASE_ID, "request:a")
        tx.append_diagnosis_event(CASE_ID, 2, {"kind": "verification_status", "payload": status})
        assert replay_verification(tx, CASE_ID, "request:a") == status
        assert replay_verification(tx, CASE_ID, "request:b") is None
        assert replay_verification(tx, "case:other", "request:a") is None
        tx.append_diagnosis_event(CASE_ID, 3, {
            "kind": "verification_interrupted", "payload": {"request_ref": "request:b"},
        })
        with pytest.raises(ContractViolation, match="VERIFICATION_ALREADY_DISPATCHED"):
            replay_verification(tx, CASE_ID, "request:b")
