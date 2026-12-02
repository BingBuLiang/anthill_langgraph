import sqlite3
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from anthill.case.budget import BudgetLedger
from anthill.case.diagnosis_trace import DiagnosisTrace
from anthill.case.evidence_access import ACCESS_LIMITS, EvidenceAccess
from anthill.case.orchestration.verification_material import VerificationMaterialRegistry
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.case import CaseRecord, DiagnosisGoal, TaskContract
from anthill.contracts.context_pack import ContextEpochs
from anthill.contracts.evidence_access import EvidenceAction
from anthill.contracts.network import ReadRequest, ReadScope
from anthill.contracts.observations import ObservationRecord, RawOutputRef


@pytest.mark.parametrize("capture, prefix, allowed", [
    ("PEER_VIEW", "10.10.10.0/24", False),
    ("TABLE", "10.10.10.0/24", False),
    ("PREFIX_AND_MORE_SPECIFICS", "10.10.10.0/24", False),
    ("PREFIX_AND_MORE_SPECIFICS", "10.10.10.1/32", True),
])
def test_assignment_registration_binds_committed_exact_observation_version(tmp_path, capture, prefix, allowed):
    case = CaseRecord(case_id="case:test", task=TaskContract(
        question="route", goal=DiagnosisGoal.single_symptom("missing"),
        readable_devices={"CE"}, allowed_operations={"READ_BGP_ROUTE"},
    ))
    store = SQLiteDomainStore(tmp_path / "case.sqlite")
    data = b"peer view contains routes\n"
    digest = store.raw_outputs(case.case_id).put(data)
    request = ReadRequest(case_id=case.case_id, request_id="r1", task_ref="assignment:1",
        device="CE", operation="READ_BGP_ROUTE",
        scope=ReadScope(vrf="default", afi_safi="ipv4",
                        table="adj_rib_in_post_policy" if capture == "PEER_VIEW" else "loc_rib"),
        args=({"prefix": prefix, "semantics": "exact_prefix", "peer": "192.0.2.6"}
              if capture == "PEER_VIEW" else {"prefix": prefix, "semantics": "exact_prefix"}))
    observation = ObservationRecord(case_id=case.case_id, observation_id="obs:1", request_id="r1",
        device="CE", operation=request.operation, request=request, collected_at=datetime.now(UTC),
        status="SUCCEEDED", raw_archive_status="AVAILABLE", task_ref="assignment:1",
        payload={"capture_scope": {"view": request.scope.table, "vrf": "default", "afi_safi": "ipv4",
                 "peer": "192.0.2.6" if capture == "PEER_VIEW" else None, "capture": capture,
                 "capture_prefix": prefix if capture == "PREFIX_AND_MORE_SPECIFICS" else None,
                 "requested_prefix": prefix, "requested_semantics": "exact_prefix"}},
        raw_output_refs=(RawOutputRef(stream="stdout", digest=digest, captured_bytes=len(data)),))
    with store.transaction() as tx:
        tx.create(case)
        tx.append_observation(observation)
    registry = VerificationMaterialRegistry("assignment:1")
    access = EvidenceAccess(store=store, case=lambda: case, actor="assignment:1", allow_text=True,
        budget=BudgetLedger(dict(ACCESS_LIMITS)), trace=DiagnosisTrace(case.case_id, store),
        epochs=ContextEpochs(), remaining_seconds=lambda: 60, persist_budget=lambda _: None,
        permits_observation=lambda row: row.request == request, permits_raw=registry.contains)
    action = EvidenceAction.model_validate({"operation": "read", "observation_ids": ["obs:1"],
                                             "stream": "stdout", "byte_range": [0, len(data)]})
    access.execute(action)
    assert access.rejection_code == "OBSERVATION_OUTSIDE_ASSIGNMENT"
    registry.register(request, observation)
    access.execute(action)
    assert access.rejection_code == (None if allowed else "OBSERVATION_OUTSIDE_ASSIGNMENT")
    assert registry.contains(observation) is allowed
    if allowed:
        for replacement in (
            {},
            {**observation.payload["capture_scope"], "capture_prefix": "10.10.10.2/32"},
            {**observation.payload["capture_scope"], "vrf": "other"},
            {**observation.payload["capture_scope"], "peer": "192.0.2.6"},
            {**observation.payload["capture_scope"], "requested_semantics": "full_table"},
        ):
            changed_scope = observation.model_copy(update={"payload": {"capture_scope": replacement}})
            candidate = VerificationMaterialRegistry("assignment:1")
            candidate.register(request, changed_scope)
            assert not candidate.contains(changed_scope)
    assert not registry.contains(observation.model_copy(update={"observation_id": "obs:2"}))
    changed_ref = observation.raw_output_refs[0].model_copy(update={"digest": "0" * 64})
    changed = observation.model_copy(update={"raw_output_refs": (changed_ref,)})
    assert not registry.contains(changed)
    assert not registry.contains(observation.model_copy(update={"request": request.model_copy(update={"args": {"prefix": "10.20.20.0/24"}})}))
    with sqlite3.connect(store.path) as db:
        db.execute("UPDATE observations SET payload = ? WHERE case_id = ? AND observation_id = ?",
                   (changed.model_dump_json(), case.case_id, observation.observation_id))
    access.execute(action)
    assert access.rejection_code == "OBSERVATION_OUTSIDE_ASSIGNMENT"
    other = VerificationMaterialRegistry("assignment:2")
    other.register(request, observation)
    assert not other.contains(observation)


def test_host_access_reuses_current_exact_capture_without_broadening_scope(tmp_path):
    from anthill.case.orchestration.verification_runner import _VerificationAssignmentSession

    case = CaseRecord(case_id="case:test", task=TaskContract(
        question="route", goal=DiagnosisGoal.single_symptom("missing"),
        readable_devices={"CE"}, allowed_operations={"READ_BGP_ROUTE"},
    ))
    store = SQLiteDomainStore(tmp_path / "case.sqlite")
    data = b"route data\n"
    digest = store.raw_outputs(case.case_id).put(data)
    request = ReadRequest(case_id=case.case_id, request_id="old", task_ref="previous",
        device="CE", operation="READ_BGP_ROUTE",
        scope=ReadScope(vrf="default", afi_safi="ipv4", table="loc_rib"),
        args={"prefix": "10.10.10.1/32", "semantics": "exact_prefix"})
    observation = ObservationRecord(case_id=case.case_id, observation_id="obs:old", request_id="old",
        device="CE", operation=request.operation, request=request, collected_at=datetime.now(UTC),
        status="SUCCEEDED", raw_archive_status="AVAILABLE", task_ref="previous",
        payload={"config_epoch": "v1", "capture_scope": {
            "view": "loc_rib", "vrf": "default", "afi_safi": "ipv4", "peer": None,
            "capture": "PREFIX_AND_MORE_SPECIFICS", "capture_prefix": "10.10.10.1/32",
            "requested_prefix": "10.10.10.1/32", "requested_semantics": "exact_prefix"}},
        raw_output_refs=(RawOutputRef(stream="stdout", digest=digest, captured_bytes=len(data)),))
    with store.transaction() as tx:
        tx.create(case)
        tx.append_observation(observation)
    work = object.__new__(_VerificationAssignmentSession)
    work.runner = SimpleNamespace(session=SimpleNamespace(case=case, epochs=ContextEpochs(config_epoch="v1")),
        read_coordinator=SimpleNamespace(read_wall_time_seconds=60))
    work.host = SimpleNamespace(now=lambda: datetime.now(UTC),
        permits_observation=lambda assignment, candidate: candidate == request)
    work.assignment = SimpleNamespace(granted_scope=SimpleNamespace(contains_exact_target=lambda _: False))
    work.verifier_material = VerificationMaterialRegistry("assignment:new")
    work.goal = SimpleNamespace(evidence_refs=(), span_refs=(), finding_refs=())
    access = EvidenceAccess(store=store, case=lambda: case, actor="assignment:new", allow_text=True,
        budget=BudgetLedger(dict(ACCESS_LIMITS)), trace=DiagnosisTrace(case.case_id, store),
        epochs=ContextEpochs(config_epoch="v1"), remaining_seconds=lambda: 60,
        persist_budget=lambda _: None, permits_observation=work.permits_observation,
        permits_raw=work.permits_raw)
    action = EvidenceAction.model_validate({"operation": "read", "observation_ids": ["obs:old"],
        "stream": "stdout", "byte_range": [0, len(data)]})
    access.execute(action)
    assert access.rejection_code is None
    assert not work.permits_raw(observation.model_copy(update={"payload": {
        **observation.payload, "config_epoch": "old"}}))
    assert not work.permits_raw(observation.model_copy(update={"payload": {
        **observation.payload, "capture_scope": {**observation.payload["capture_scope"], "capture": "TABLE"}}}))
    assert not work.permits_observation(observation.model_copy(update={"request": request.model_copy(
        update={"args": {"prefix": "10.10.10.2/32"}})}))


@pytest.mark.parametrize("kind", ["evidence", "span", "finding"])
def test_explicit_goal_handoff_resolves_observation_and_keeps_guards(tmp_path, kind):
    from datetime import timedelta
    from anthill.case.orchestration.verification_runner import _VerificationAssignmentSession
    from anthill.contracts.evidence_access import EvidenceSpan

    case = CaseRecord(case_id="case:handoff", task=TaskContract(
        question="route", goal=DiagnosisGoal.single_symptom("missing"),
        readable_devices={"CE"}, allowed_operations={"READ_BGP_ROUTE"}))
    store = SQLiteDomainStore(tmp_path / "case.sqlite")
    data = b"old route data\n"
    digest = store.raw_outputs(case.case_id).put(data)
    request = ReadRequest(case_id=case.case_id, request_id="old", task_ref="previous",
        device="CE", operation="READ_BGP_ROUTE",
        scope=ReadScope(vrf="default", afi_safi="ipv4", table="loc_rib"),
        args={"prefix": "10.10.10.1/32", "semantics": "exact_prefix"})
    row = ObservationRecord(case_id=case.case_id, observation_id="obs:old", request_id="old",
        device="CE", operation=request.operation, request=request,
        collected_at=datetime.now(UTC) - timedelta(hours=1), status="SUCCEEDED",
        raw_archive_status="AVAILABLE", task_ref="previous", payload={"config_epoch": "v1",
        "capture_scope": {"view": "loc_rib", "vrf": "default", "afi_safi": "ipv4", "peer": None,
            "capture": "PREFIX_AND_MORE_SPECIFICS", "capture_prefix": "10.10.10.1/32",
            "requested_prefix": "10.10.10.1/32", "requested_semantics": "exact_prefix"}},
        raw_output_refs=(RawOutputRef(stream="stdout", digest=digest, captured_bytes=len(data)),))
    span = EvidenceSpan(span_id="span:1", observation_id=row.observation_id, stream="stdout",
        start_byte=0, end_byte=len(data), blob_digest=digest, slice_digest=digest,
        retained_by="previous", receipt_id="receipt:1")
    with store.transaction() as tx:
        tx.create(case)
        tx.append_observation(row)
        tx.retain_span(case.case_id, span)
    evidence = SimpleNamespace(evidence_id="evidence:1", observation_id=row.observation_id)
    finding = SimpleNamespace(finding_id="finding:1", evidence_refs=("evidence:1",))
    session = SimpleNamespace(case=case, store=store, epochs=ContextEpochs(config_epoch="v1"),
        ledger=SimpleNamespace(active_for_case=lambda case_id: (evidence,) if case_id == case.case_id else ()),
        current_pairs=lambda: ((None, finding),))
    work = object.__new__(_VerificationAssignmentSession)
    work.runner = SimpleNamespace(session=session, read_coordinator=SimpleNamespace(read_wall_time_seconds=60))
    work.host = SimpleNamespace(now=lambda: datetime.now(UTC),
        permits_observation=lambda assignment, candidate: candidate == request)
    work.assignment = SimpleNamespace(granted_scope=SimpleNamespace(contains_exact_target=lambda _: False))
    work.verifier_material = VerificationMaterialRegistry("assignment:new")
    work.goal = SimpleNamespace(evidence_refs=("evidence:1",) if kind == "evidence" else (),
        span_refs=("span:1",) if kind == "span" else (),
        finding_refs=("finding:1",) if kind == "finding" else ())
    access = EvidenceAccess(store=store, case=lambda: case, actor="assignment:new", allow_text=True,
        budget=BudgetLedger(dict(ACCESS_LIMITS)), trace=DiagnosisTrace(case.case_id, store),
        epochs=session.epochs, remaining_seconds=lambda: 60, persist_budget=lambda _: None,
        permits_observation=work.permits_observation, permits_raw=work.permits_raw,
        observation_is_fresh=work.observation_is_fresh)
    action = EvidenceAction.model_validate({"operation": "read", "observation_ids": [row.observation_id],
        "stream": "stdout", "byte_range": [0, len(data)]})
    access.execute(action)
    assert access.rejection_code is None
    assert not work.permits_raw(row.model_copy(update={"case_id": "case:other"}))
    assert not work.permits_raw(row.model_copy(update={"payload": {**row.payload, "config_epoch": "v2"}}))
    assert not work.permits_raw(row.model_copy(update={"payload": {**row.payload,
        "capture_scope": {**row.payload["capture_scope"], "capture": "TABLE"}}}))
    work.host.permits_observation = lambda *_: False
    assert not work.permits_raw(row)
    work.host.permits_observation = lambda *_: True
    work.goal = SimpleNamespace(evidence_refs=(), span_refs=(), finding_refs=())
    assert not work.permits_raw(row)
