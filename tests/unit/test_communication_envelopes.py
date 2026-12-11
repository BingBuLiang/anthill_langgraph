"""The protocol record shares actual Case transaction and routing semantics."""

import sqlite3
from pathlib import Path

import pytest
from pydantic import TypeAdapter, ValidationError

from anthill.case.scoping import initialize_scope
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.case import CaseRecord, DiagnosisGoal, TaskContract
from anthill.contracts.communication import (
    AgentEndpoint, CommunicationAction, CommunicationEnvelope, ContextStatement,
    HandoffEnvelope, ReportEnvelope, RequestEnvelope, ScopingHandoffPayload,
    ScopingReportPayload, ScopingRequestPayload, VerificationReportPayload,
    VerificationRequestPayload, communication_message_id, root_task_ref,
)
from anthill.contracts.enums import CaseStatus
from anthill.contracts.errors import ContractViolation

CASE_ID = "case:communication"
GDA = AgentEndpoint(role="diagnosis.general", execution_ref="diagnosis.general:actual")
HVA = AgentEndpoint(role="diagnosis.verifier", execution_ref="assignment:actual")
SCOPING = AgentEndpoint(role="diagnosis.scoping", execution_ref="scoping:actual")
OTHER_GDA = AgentEndpoint(role="diagnosis.general", execution_ref="diagnosis.general:wrong")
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
        tx.append_communication(handoff(receiver=OTHER_GDA), action=ACTION)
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
        **metadata("REQUEST", parent, SCOPING, correlation_ref=parent.execution_ref if parent == HVA else None),
        payload=ScopingRequestPayload(question="Which endpoint was observed?", purpose="Resolve attribution."),
    )
    report = ReportEnvelope(
        **metadata("REPORT", SCOPING, parent, SECOND, correlation_ref=request.message_id),
        payload=ScopingReportPayload(answer_status="PARTIAL"),
    )
    wrong_parent = AgentEndpoint(role=parent.role, execution_ref="other-execution")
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
        goal_id="goal:1", case_id=CASE_ID, diagnosis_revision=1,
        question="Does the condition contribute?", purpose="CONFIRM_MECHANISM",
        requested_scope_ref="scope:1", hypothesis_refs=("hyp:test",),
        expected_decision_impact="Verify premise.",
    )
    request = RequestEnvelope(**metadata("REQUEST", GDA, HVA), payload=goal)
    fields = dict(
        goal_id=goal.goal_id, case_id=CASE_ID, assignment_ref=HVA.execution_ref,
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
    with pytest.raises(ValidationError):
        ReportEnvelope(
            **metadata("REPORT", HVA, GDA, SECOND, correlation_ref=request.message_id),
            payload=VerificationReportPayload(**(fields | {"assignment_ref": "assignment:other"})),
        )
    with store.transaction() as tx:
        tx.append_communication(request, action=ACTION)
    with pytest.raises(ContractViolation, match="GOAL_MISMATCH"), store.transaction() as tx:
        tx.append_communication(report.model_copy(update={
            "payload": proposal.model_copy(update={"goal_id": "goal:other"}),
        }), action=SECOND)
    with store.transaction() as tx:
        assert tx.append_communication(report, action=SECOND) == report
