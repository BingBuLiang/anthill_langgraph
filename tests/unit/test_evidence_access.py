from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from sqlite3 import IntegrityError
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from anthill.evidence.citations import merge_ranges
from anthill.evidence.coverage import unread_handoffs
from anthill.workbench import working_set
from anthill.host.budget import BudgetLedger
from anthill.infrastructure.diagnosis_trace import DiagnosisTrace
from anthill.host.evidence_execution import EvidenceAccess, coverage_principal
from anthill.host.budget import ACCESS_LIMITS
from anthill.evidence.references import ReferenceIssue
from anthill.infrastructure.storage.sqlite_store import DomainTransaction, SQLiteDomainStore
from anthill.case.records import CaseRecord, DiagnosisGoal, TaskContract
from anthill.network.object_ref import ObjectRef
from anthill.evidence.epochs import ContextEpochs
from anthill.host.resources import BudgetResource
from anthill.network.read_types import ObjectType
from anthill.evidence.status import ObservationStatus
from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.evidence.records import Coverage, EvidenceRecord, VersionAnchor
from anthill.agents.inspection import EvidenceAction
from anthill.network.reads import ReadRequest
from anthill.evidence.observation_records import ObservationRecord, RawOutputRef
from anthill.network.raw_outputs import MAX_WINDOW_BYTES


@pytest.fixture
def archive(tmp_path):
    case = CaseRecord(case_id="case:access", task=TaskContract(
        question="Where is the route?", goal=DiagnosisGoal.single_symptom("route missing"),
        readable_devices={"CE", "CE2", "CE3", "CE4"}, allowed_operations={"READ_DEVICE_CONFIG"},
        allowed_config_sections={"bgp"},
    ))
    store = SQLiteDomainStore(tmp_path / "access.sqlite")
    with store.transaction() as tx:
        tx.create(case)

    def record(
        oid: str, data: bytes, *, truncated: bool = False, device: str = "CE", stderr: bytes = b"",
        state_epoch: str | None = None,
    ):
        archive = store.raw_outputs(case.case_id)
        digest = archive.put(data)
        refs = [RawOutputRef(stream="stdout", digest=digest, captured_bytes=len(data),
                            truncated=truncated, capture_complete=not truncated)]
        if stderr:
            refs.append(RawOutputRef(stream="stderr", digest=archive.put(stderr),
                                     captured_bytes=len(stderr), capture_complete=True))
        request = ReadRequest(
            case_id=case.case_id, request_id=oid, device=device, operation="READ_DEVICE_CONFIG",
            args={"section": "bgp"},
        )
        observation = ObservationRecord(
            case_id=case.case_id, observation_id=oid, request_id=oid, device=device,
            operation=request.operation, request=request, collected_at=datetime.now(UTC),
            status=ObservationStatus.SUCCEEDED, raw_archive_status="AVAILABLE",
            payload={"config_epoch": "old", **({"state_epoch": state_epoch} if state_epoch else {})}, truncated=truncated, raw_output_refs=tuple(refs),
        )
        with store.transaction() as tx:
            tx.append_observation(observation)
        return observation

    trace = DiagnosisTrace(case.case_id, store)

    def access(allowed=True, *, limits=None, remaining=60, actor="diagnosis", coverage=None, budget=None, windows=None):
        return EvidenceAccess(
            store=store, case=lambda: case, actor=actor, allow_text=allowed, trace=trace,
            budget=budget if budget is not None else BudgetLedger(dict(ACCESS_LIMITS) if limits is None else limits),
            epochs=ContextEpochs(config_epoch="new"), remaining_seconds=lambda: remaining,
            persist_budget=lambda _: None,
            principal_confirmed_coverage=coverage, role_windows=windows,
        )

    return record, access, store, case


def perform(session, **params):
    session.execute(EvidenceAction.model_validate(params))
    feedback = session.take_feedback()
    assert feedback is not None
    return feedback


def read(session, oid, start, end):
    return perform(session, operation="restore", observation_ids=[oid], stream="stdout",
                   byte_range=(start, end))


def restore_span(session, oid, total):
    start = 0
    feedbacks = []
    while start < total:
        end = min(start + MAX_WINDOW_BYTES, total)
        feedbacks.append(read(session, oid, start, end))
        start = end
    return feedbacks


def send(session, invocation, *feedbacks):
    windows = working_set.select_working_set(session, [dict(feedback) for feedback in feedbacks])
    session.dispatch_working_set(invocation, windows)
    session.confirm_working_set(invocation, windows)
    return windows


def cite(session, receipt, bounds=None):
    selector = f"{receipt}@{bounds[0]}:{bounds[1]}" if bounds else receipt
    ref = session.stage_receipt_span(selector)
    case_id = session.case().case_id
    try:
        with session.store.transaction() as tx:
            session.commit_staged_spans(tx, (ref,))
    finally:
        session.discard_staged_spans()
    with session.store.transaction(write=False) as tx:
        return tx.span(case_id, ref)


def test_visible_search_reuses_only_confirmed_current_archive_windows(archive):
    record, access, store, case = archive
    oid = "obs:search-reuse"
    raw = b"interface test1\n ip address 192.0.2.1\n"
    session = access(actor="assignment:first")
    session.epochs = ContextEpochs(config_epoch="old")
    args = {"operation": "search", "observation_ids": [oid], "query": "ip address"}
    assert perform(session, **args)["status"] == "REJECTED"
    record(oid, raw)
    first = perform(session, **args)
    assert first["status"] == "OK"
    first = perform(session, **args)  # First result was never delivered.
    assert first["status"] == "OK"
    first = session.prepare_delivery(first, "search:1")
    assert first["status"] == "OK"
    send(session, "search:1", first)
    session.delivered(first, "search:1")
    before = dict(session.budget.used)
    reused = perform(session, **args)
    assert reused["status"] == "REUSED_QUERY"
    assert session.budget.used[BudgetResource.EVIDENCE_ACCESS] == before[BudgetResource.EVIDENCE_ACCESS] + 1
    assert session.budget.used[BudgetResource.ARCHIVE_SCAN_BYTES] == before[BudgetResource.ARCHIVE_SCAN_BYTES]
    assert session.access_events()[-1]["payload"]["backend_executed"] is False

    sibling = access(actor="assignment:second")
    sibling.epochs = session.epochs
    assert perform(sibling, **args)["status"] == "OK"
    assert perform(session, byte_range=(0, len(raw) - 1), **args)["status"] == "OK"
    # A fresh SDK request can omit a query result. The earlier Receipt remains citable.
    cap = session.raw_turn_bytes
    session.raw_turn_bytes = 0
    assert not send(session, "capacity-eviction")
    session.raw_turn_bytes = cap
    assert perform(session, **args)["status"] == "OK"
    restored = perform(session, operation="restore", observation_ids=[oid], stream="stdout")
    assert restored["status"] == "OK" and restored["windows"]
    session.permits_observation = lambda _: False
    assert perform(session, **args)["status"] == "REJECTED"
    session.permits_observation = None
    evidence = EvidenceRecord(
        evidence_id=f"ev:{oid}:raw-cli", case_id=case.case_id, observation_id=oid,
        subject_key="CE", origin="EXPLICIT_CONFIG",
        coverage=Coverage(domain=oid, completeness="PARTIAL", negative_proof="OPEN_WORLD"),
        version=VersionAnchor(observed_at=datetime.now(UTC)), parser_version="fixture",
        fact={"kind": "raw_cli"},
    )
    with store.transaction() as tx:
        tx.append_evidence(evidence)
        tx.mark_evidence_invalid(case.case_id, evidence.evidence_id, "superseded")
    assert perform(session, **args)["status"] != "REUSED_QUERY"


def test_closing_workbench_rechecks_current_authority_and_applicability(archive):
    record, access, _, _ = archive
    raw = b"interface eth0 reported up\n"
    for device in ("CE", "CE2", "CE3"):
        record(f"obs:{device}", raw, device=device)
    session = access()
    session.epochs = ContextEpochs(config_epoch="old")
    assert len(send(session, "open", *(
        read(session, f"obs:{device}", 0, len(raw)) for device in ("CE", "CE2", "CE3")
    ))) == 3
    session.execute(EvidenceAction.model_validate({
        "operation": "search", "observation_ids": ["obs:CE3"], "query": "nonexistent",
    }))
    state = session.detach_feedback()
    session.permits_observation = lambda row: row.device != "CE2"
    session.observation_is_fresh = lambda row: row.device != "CE3"
    stale_search, *_ = session.revalidate_detached(state, current_only=True)
    assert stale_search["status"] == "REJECTED" and "matches" not in stale_search
    [retained] = working_set.select_working_set(session, [stale_search], current_stdout_only=True)
    assert retained["observation_id"] == "obs:CE"
    assert len(session.receipts) == 3


@pytest.mark.parametrize("limit,via_wire", [(8192, False), (2500, False), (2500, True)])
def test_scoping_closing_retains_multiple_slices_and_never_grants_undelivered(archive, limit, via_wire):
    record, access, _, _ = archive
    oid = "obs:two-windows"
    data = b"default route via the unresolved next hop\n" + b"x" * 6100
    record(oid, data)
    record("obs:never-presented", b"available in archive, never delivered")
    session = access(actor="diagnosis.scoping:initial")
    session.epochs = ContextEpochs(config_epoch="old")
    original = send(session, "investigate", *restore_span(session, oid, len(data)))
    assert len(original) == 2
    prior = set(session.receipts)
    if not via_wire:
        session.raw_turn_bytes = limit
    def fits(rows):
        return not via_wire or sum(len(w["text"].encode()) for w in rows) <= limit
    windows = working_set.select_working_set(session, [], current_stdout_only=True, fits=fits)
    session.dispatch_working_set("closing", windows)
    event = session.access_events()[-1]["payload"]
    assert event["charged_bytes"] == 0
    assert {w["receipt_id"] for w in event["windows"]} == {w["receipt_id"] for w in windows}
    assert {w["observation_id"] for w in windows} == {oid}
    if limit >= len(data):
        assert b"".join(w["text"].encode() for w in windows) == data
        assert event["omitted_windows"] == []
    else:
        assert [(w["start_byte"], w["end_byte"]) for w in windows] == [(MAX_WINDOW_BYTES, len(data))]
        [omission] = event["omitted_windows"]
        assert (omission["start_byte"], omission["end_byte"]) == (0, MAX_WINDOW_BYTES)
        assert omission["reason"] == "CAPACITY_PRESSURE" and omission["was_active"]
        assert omission["code"] == ("MODEL_INPUT_CAPACITY" if via_wire else "WORKING_SET_CAPACITY")
    session.confirm_working_set("closing", windows)
    assert set(session.receipts) == prior


def test_topology_reuse_requires_same_authority_and_visible_result(archive):
    _, access, _, _ = archive
    session = access()
    authority = ["CE"]
    backend = []

    def projection():
        backend.append(tuple(authority))
        return SimpleNamespace(nodes=tuple(SimpleNamespace(
            object=ObjectRef(object_type=ObjectType.DEVICE, identity={"device": device}),
            model_dump=lambda *, device=device, **_: {"id": device, "object": {"device": device}},
        ) for device in authority))

    session.relations = projection
    session.topology_devices = lambda: frozenset(authority)
    session.topology_query_stamp = lambda: tuple(authority)
    args = {"operation": "query_topology", "mode": "LIST_DEVICES"}
    first = perform(session, **args)
    assert first["devices"][0]["id"] == "CE"
    assert session.prepare_delivery(first, "first")["devices"] == first["devices"]
    session.delivered(first, "first")
    reused = perform(session, **args)
    assert reused["status"] == "REUSED_QUERY" and reused["new_knowledge"] is False
    assert backend == [("CE",)]
    authority.append("CE2")
    assert session.prepare_delivery(reused, "next")["code"] == "QUERY_CONTEXT_CHANGED"
    assert [row["id"] for row in perform(session, **args)["devices"]] == ["CE", "CE2"]
    assert backend == [("CE",), ("CE", "CE2")]


def test_rejected_read_audits_target_without_raw_content(archive):
    record, open_access, _, _ = archive
    record("obs:restricted", b"private raw content")
    session = open_access()
    session.permits_observation = lambda _: False
    feedback = read(session, "obs:restricted", 0, 5)
    assert feedback["code"] == "OBSERVATION_OUTSIDE_ASSIGNMENT"
    event = session.access_events()[-1]["payload"]
    assert event["observation_id_sha256"] == [sha256(b"obs:restricted").hexdigest()]
    assert "obs:restricted" not in str(event)
    assert "private raw content" not in str(event)
    assert "observation_id_sha256" not in feedback


@pytest.mark.parametrize("length", [2048, 2049, 2832, 4096])
def test_working_set_has_no_per_window_threshold(archive, length):
    record, open_access, store, case = archive
    data = b"x" * length
    row = record("obs:sized", data)
    session = open_access()
    session.epochs = ContextEpochs(config_epoch="old")
    send(session, "first", read(session, row.observation_id, 0, length))
    [window] = working_set.select_working_set(session, [])
    assert (window["start_byte"], window["end_byte"]) == (0, length)
    assert window["slice_digest"] == sha256(data).hexdigest()
    span, source = session.resolve_span(window["evidence_ref"], "basis_refs[0]", delivered=True)
    assert source.observation_id == row.observation_id
    assert (span.start_byte, span.end_byte, span.slice_digest) == (0, length, window["slice_digest"])
    if length > 2048:
        with store.transaction() as tx:
            with pytest.raises(ContractViolation, match="SPAN_RETENTION_LIMIT"):
                tx.retain_span(case.case_id, span)
            assert tx.span(case.case_id, span.span_id) is None
        with pytest.raises(ContractViolation, match="EVIDENCE_WINDOW_TOO_WIDE"):
            cite(session, window["receipt_id"])


def test_working_set_exact_duplicates_and_union_coverage(archive):
    record, open_access, _, _ = archive
    data = b"abcdefghijklmnopqrstuv"
    record("obs:ranges", data)
    session = open_access()
    session.epochs = ContextEpochs(config_epoch="old")
    send(session, "first", read(session, "obs:ranges", 0, 4))
    send(session, "second", read(session, "obs:ranges", 8, 12))
    feedback = read(session, "obs:ranges", 2, 10)
    assert feedback["visible_ranges"] == [[2, 4], [8, 10]]
    assert [(row["start_byte"], row["end_byte"]) for row in feedback["windows"]] == [(4, 8)]
    sent = send(session, "joint", feedback, read(session, "obs:ranges", 3, 7))
    assert merge_ranges([(row["start_byte"], row["end_byte"]) for row in sent]) == [[0, 12]]
    assert sum(len(row["text"].encode()) for row in sent) == 12
    deliveries = [row["payload"] for row in session.access_events() if row["kind"] == "evidence_window_delivered"]
    assert sum(row["new_coverage_bytes"] for row in deliveries) == 12
    assert all(data[row["start_byte"]:row["end_byte"]] == row["text"].encode() for row in sent)


def test_working_set_rechecks_permission_archive_and_budgets(archive, monkeypatch):
    from anthill.contracts.errors import ContractViolation

    record, open_access, store, _ = archive
    text = b"substantive route evidence"
    record("obs:valid", text)
    record("obs:revoked", text + b"!")
    session = open_access()
    session.epochs = ContextEpochs(config_epoch="old")
    for oid in ("obs:valid", "obs:revoked"):
        feedback = read(session, oid, 0, len(text))
        prepared = session.prepare_delivery(feedback, oid)
        send(session, oid, prepared)
    before = session.budget.used[BudgetResource.ARCHIVE_SCAN_BYTES]
    windows = working_set.select_working_set(session, [])
    assert len(windows) == 2
    after = session.budget.used[BudgetResource.ARCHIVE_SCAN_BYTES]
    assert after - before == 2 * len(text) + 1

    session.permits_raw = lambda row, _: row.observation_id == "obs:valid"
    assert [row["observation_id"] for row in working_set.select_working_set(session, [])] == ["obs:valid"]
    assert not session.delivered_answer_receipts("obs:revoked")
    session.permits_raw = None
    raw = BudgetResource.MODEL_RAW_BYTES
    usage = session.budget.used[raw]
    prepared = working_set.select_working_set(session, [])
    session.permits_raw = lambda row, _: row.observation_id == "obs:valid"
    with pytest.raises(PermissionDenied, match="RAW_CAPTURE_OUTSIDE_ASSIGNMENT"):
        session.dispatch_working_set("revoked-after-preparation", prepared)
    assert session.budget.used[raw] == usage
    session.permits_raw = None
    session.budget.limits[raw] = 0
    assert working_set.select_working_set(session, []) == []
    session.budget.limits[raw] = ACCESS_LIMITS[raw]
    scan = BudgetResource.ARCHIVE_SCAN_BYTES
    session.budget.limits[scan] = session.budget.used[scan]
    assert working_set.select_working_set(session, []) == []
    session.budget.limits[scan] = ACCESS_LIMITS[scan]
    read_output = store.read_raw_output

    def corrupt(case, observation_id, stream, **options):
        if observation_id == "obs:revoked":
            raise ContractViolation("RAW_OUTPUT_CORRUPT")
        return read_output(case, observation_id, stream, **options)

    monkeypatch.setattr(store, "read_raw_output", corrupt)
    assert [row["observation_id"] for row in working_set.select_working_set(session, [])] == ["obs:valid"]
    assert not session.delivered_answer_receipts("obs:revoked")
    assert any(row["payload"].get("code") == "RAW_OUTPUT_CORRUPT"
               for row in session.access_events() if row["kind"] == "evidence_carry_revalidated")


def test_detached_feedback_preserves_each_window_until_delivery(archive):
    record, open_access, _, _ = archive
    record("obs:first", b"first substantive result")
    record("obs:second", b"second substantive result")
    session = open_access()
    states = []
    for oid in ("obs:first", "obs:second"):
        assert session.execute(EvidenceAction.model_validate({"operation": "restore", "observation_ids": [oid],
            "stream": "stdout", "byte_range": [0, 5]}))
        states.append(session.detach_feedback())
    ids = [state[0]["windows"][0]["receipt_id"] for state in states]
    assert all(identity not in session.receipts for identity in ids)
    send(session, "scoping:2", *(
        session.revalidate_detached(state, f"scoping:2:{index}")[0]
        for index, state in enumerate(states)
    ))
    assert all(identity in session.receipts for identity in ids)
    assert session.budget.used[BudgetResource.EVIDENCE_ACCESS] == 2


def test_detached_feedback_rechecks_revoked_raw_permission(archive):
    record, open_access, _, _ = archive
    record("obs:first", b"first substantive result")
    session = open_access()
    session.execute(EvidenceAction.model_validate({"operation": "restore", "observation_ids": ["obs:first"],
        "stream": "stdout", "byte_range": [0, 5]}))
    state = session.detach_feedback()
    session.permits_raw = lambda *_: False
    checked = session.revalidate_detached(state)
    assert checked[0]["status"] == "REJECTED"
    assert not checked[1]
    send(session, "scoping:2", checked[0])
    assert not session.receipts


def test_detached_feedback_is_not_acknowledged_by_later_rejection(archive):
    record, open_access, _, _ = archive
    record("obs:first", b"first substantive result")
    session = open_access()
    assert session.execute(EvidenceAction.model_validate({"operation": "restore", "observation_ids": ["obs:first"],
        "stream": "stdout", "byte_range": [0, 5]}))
    state = session.detach_feedback()
    identity = state[0]["windows"][0]["receipt_id"]
    assert not session.execute(EvidenceAction.model_validate({"operation": "restore", "observation_ids": ["obs:missing"],
        "stream": "stdout", "byte_range": [0, 5]}))
    assert session.rejection_code is not None
    assert identity not in session.receipts
    send(session, "scoping:2", session.revalidate_detached(state)[0])
    assert identity in session.receipts


def test_search_overlap_cursor_and_actual_read_budget(archive):
    record, open_access, _, _ = archive
    needle = "接口".encode()
    data = b"x" * 65_534 + needle + b"\n" + (needle + b"\n") * 13
    record("obs:search", data, truncated=True)
    session = open_access()
    params = dict(operation="search", observation_ids=["obs:search"],
                  stream="stdout", query="接口")
    first = perform(session, **params)
    assert first["windows"][0]["match_start"] == 65_534
    assert first["verified_bytes"] == len(data) and first["truncated"]
    assert first["scanned_range"][1] < len(data)
    assert perform(session, **(params | {"query": "other"}),
                   cursor=first["next_cursor"])["code"] == "EVIDENCE_CURSOR_MISMATCH"
    hits = [row["match_start"] for row in first["windows"]]
    cursor = first["next_cursor"]
    while cursor:
        next_page = perform(session, **params, cursor=cursor)
        hits.extend(row["match_start"] for row in next_page["windows"])
        cursor = next_page["next_cursor"]
    assert len(hits) == len(set(hits)) == 14
    assert session.budget.used[BudgetResource.ARCHIVE_SCAN_BYTES] == 3 * len(data)
    missing = perform(session, **(params | {"query": "absent"}))
    assert missing["windows"] == [] and missing["next_cursor"] is not None


def test_cross_agent_span_identity_and_overlap_preserve_receipt_scope(archive):
    record, open_access, _, _ = archive
    data = b"router bgp 65000\n neighbor 192.0.2.1 remote-as 65001\n"
    record("obs:one", data)
    record("obs:two", data)
    first, second = open_access(), open_access(actor="verifier")
    first.epochs = second.epochs = ContextEpochs(config_epoch="old")

    def delivered_window(session, oid):
        feedback = read(session, oid, 0, len(data))
        session.delivered(feedback, "test")
        return feedback["windows"][0]["receipt_id"]

    receipt = delivered_window(first, "obs:one")
    with pytest.raises(ContractViolation, match="EVIDENCE_WINDOW_NOT_DELIVERED"):
        cite(second, receipt)
    first_span = cite(first, receipt, (0, 16))
    span_id = first_span.span_id
    assert second.has_span(span_id)
    with pytest.raises(ReferenceIssue, match="EVIDENCE_SPAN_NOT_DELIVERED"):
        second.resolve_span(span_id, "span_refs", delivered=True)
    second.permits_observation = lambda _: False
    with pytest.raises(ReferenceIssue, match="EVIDENCE_SPAN_OUTSIDE_SCOPE"):
        second.resolve_span(span_id, "span_refs", delivered=True)
    second.permits_observation = None
    second_receipt = delivered_window(second, "obs:one")
    same = cite(second, second_receipt, (0, 16))
    assert same.span_id == first_span.span_id
    overlap = cite(second, second_receipt, (8, 24))
    different_receipt = delivered_window(second, "obs:two")
    separate = cite(second, different_receipt, (0, 16))
    original = first_span
    assert original.overlaps(overlap)
    assert not original.overlaps(separate)
    assert original.span_id != separate.span_id
    assert not original.overlaps(original.model_copy(update={"stream": "stderr"}))
    assert not original.overlaps(original.model_copy(update={"blob_digest": "0" * 64}))
    assert not original.overlaps(original.model_copy(update={"start_byte": 16, "end_byte": 24}))


def test_legacy_identity_never_substitutes_for_authorized_delivery(archive):
    from hashlib import sha256
    from json import dumps

    from anthill.evidence.excerpts import EvidenceSpan

    record, open_access, store, case = archive
    data = b"router bgp 65000\n neighbor 192.0.2.1 remote-as 65001\n"
    obs = record("obs:legacy", data)
    start, end = 0, 16
    blob = obs.raw_output_refs[0].digest
    digest = sha256(data[start:end]).hexdigest()
    legacy_id = "span:" + sha256(dumps([
        case.case_id, obs.observation_id, "stdout", start, end, digest,
    ]).encode()).hexdigest()
    legacy = EvidenceSpan(span_id=legacy_id, observation_id=obs.observation_id,
        stream="stdout", start_byte=start, end_byte=end, blob_digest=blob,
        slice_digest=digest, retained_by="old", receipt_id="old")
    with store.transaction() as tx:
        tx.retain_span(case.case_id, legacy)
    session = open_access(actor="verifier")
    session.epochs = ContextEpochs(config_epoch="old")
    feedback = read(session, obs.observation_id, start, end)
    receipt = feedback["windows"][0]["receipt_id"]
    with pytest.raises(ContractViolation, match="EVIDENCE_WINDOW_NOT_DELIVERED"):
        cite(session, receipt)
    feedback = read(session, obs.observation_id, start, end)
    session.delivered(feedback, "test")
    receipt = feedback["windows"][0]["receipt_id"]
    current = cite(session, receipt)
    assert current.span_id == feedback["windows"][0]["evidence_ref"]
    assert current.span_id != legacy_id
    with store.transaction(write=False) as tx:
        assert tx.span(case.case_id, legacy_id) == legacy
        assert tx.span(case.case_id, current.span_id) == current
    denied = open_access(actor="denied")
    denied.permits_raw = lambda *_: False
    with pytest.raises(ContractViolation, match="EVIDENCE_WINDOW_NOT_DELIVERED"):
        cite(denied, receipt)


def test_conflicting_canonical_span_source_is_rejected(archive):
    from hashlib import sha256
    from json import dumps

    from anthill.evidence.excerpts import EvidenceSpan

    record, open_access, store, case = archive
    data = b"router bgp 65000\n"
    obs = record("obs:conflict", data)
    digest = sha256(data).hexdigest()
    forged_id = "span:" + sha256(dumps([
        case.case_id, obs.observation_id, "stdout", digest, 0, len(data),
    ]).encode()).hexdigest()
    forged = EvidenceSpan(span_id=forged_id, observation_id=obs.observation_id,
        stream="stdout", start_byte=0, end_byte=len(data), blob_digest="0" * 64,
        slice_digest=digest, retained_by="old", receipt_id="old")
    with store.transaction() as tx:
        tx.retain_span(case.case_id, forged)
    session = open_access()
    session.epochs = ContextEpochs(config_epoch="old")
    feedback = read(session, obs.observation_id, 0, len(data))
    session.delivered(feedback, "test")
    with pytest.raises(ContractViolation, match="conflicting span ID"):
        cite(session, feedback["windows"][0]["receipt_id"])


def test_retention_requires_delivery_contiguous_range_and_matching_bytes(archive, monkeypatch):
    record, open_access, store, case = archive
    observation = record("obs:seen", b"line one\r\nline two\n\xff")
    session = open_access()
    session.epochs = ContextEpochs(config_epoch="old")
    first = read(session, observation.observation_id, 0, 8)
    (window,) = first["windows"]
    with pytest.raises(ContractViolation, match="EVIDENCE_WINDOW_NOT_DELIVERED"):
        cite(session, window["receipt_id"])
    delivered = read(session, observation.observation_id, 0, 8)
    (window,) = delivered["windows"]
    session.delivered(delivered, "diag:1")
    receipt = window["receipt_id"]
    later = read(session, observation.observation_id, 10, 17)
    session.delivered(later, "diag:2")
    with pytest.raises(ContractViolation, match="EVIDENCE_WINDOW_NOT_DELIVERED"):
        cite(session, receipt, (0, 17))
    with pytest.raises(ContractViolation, match="EVIDENCE_WINDOW_NOT_DELIVERED"):
        cite(open_access(actor="verifier"), receipt)
    invalid = read(session, observation.observation_id, 19, 20)
    assert invalid["windows"][0]["receipt_id"] is None
    original = DomainTransaction.retain_span

    def fail(tx, case_id, span):
        original(tx, case_id, span)
        raise IntegrityError("fixture rollback")

    with monkeypatch.context() as patch:
        patch.setattr(DomainTransaction, "retain_span", fail)
        with pytest.raises(ContractViolation, match="rollback"):
            cite(session, receipt)
    with store.transaction(write=False) as tx:
        assert not tx.spans(case.case_id)
    retained = cite(session, receipt, (1, 7))
    assert cite(session, receipt, (1, 7)) == retained
    other = open_access(actor="verifier")
    selected = perform(
        other, operation="restore", observation_ids=[observation.observation_id],
        stream="stdout", byte_range=(1, 7),
    )
    assert selected["windows"][0]["text"] == "ine on"
    (blob,) = Path(store.path.parent).rglob(retained.blob_digest)
    blob.write_bytes(b"x" * observation.raw_output_refs[0].captured_bytes)
    rejected = perform(
        other, operation="restore", observation_ids=[observation.observation_id],
        stream="stdout", byte_range=(1, 7),
    )
    assert rejected["code"] == "RAW_OUTPUT_DIGEST_MISMATCH"
    with pytest.raises(ContractViolation, match="RAW_OUTPUT_DIGEST_MISMATCH"):
        cite(session, receipt)


@pytest.mark.parametrize(("options", "expected"), [
    ({"allowed": False}, "MODEL_RAW_OUTPUT_NOT_AUTHORIZED"),
    ({"remaining": 0}, "EVIDENCE_ACCESS_DEADLINE"),
    ({"limits": {}}, "EVIDENCE_ACCESS_EXHAUSTED"),
    ({"limits": {BudgetResource.EVIDENCE_ACCESS: 1}}, "ARCHIVE_SCAN_BYTES_EXHAUSTED"),
])
def test_access_rejection_precedes_disk_io(archive, monkeypatch, options, expected):
    record, open_access, store, _ = archive
    record("obs:protected", b"sensitive data")
    session = open_access(**options)

    def unexpected(*_args, **_kwargs):
        raise AssertionError("unauthorized blob read")

    monkeypatch.setattr(store, "read_raw_output", unexpected)
    assert read(session, "obs:protected", 0, 1)["code"] == expected
    assert not session.budget.used


def test_action_schema_rejects_agent_authority_fields():
    for key in ("case_id", "digest", "path", "actor"):
        with pytest.raises(ValidationError):
            EvidenceAction.model_validate({
                "operation": "restore", "observation_ids": ["obs:1"], "stream": "stdout",
                "byte_range": [0, 1], key: "fake",
            })


def test_historical_redelivery_and_cleanup_leave_existing_authority_intact(archive):
    record, open_access, store, case = archive
    source = record("obs:historical-replay", b"valid historical bytes")
    session = open_access(actor="assignment:one")
    other = open_access(actor="assignment:two")
    feedback = read(session, source.observation_id, 0, 22)
    first = session.prepare_delivery(feedback, "llm:failed")
    assert first["windows"][0]["epoch_match"] == "HISTORICAL"
    receipt = first["windows"][0]["receipt_id"]
    assert receipt not in session.receipts
    used = session.budget.used[BudgetResource.EVIDENCE_ACCESS]
    session.budget.limits[BudgetResource.EVIDENCE_ACCESS] = used

    first_sent = working_set.select_working_set(session, [dict(first)])
    session.dispatch_working_set("llm:failed", first_sent)
    redelivery = session.prepare_delivery(feedback, "llm:success")
    second_sent = working_set.select_working_set(session, [dict(redelivery)])
    session.dispatch_working_set("llm:success", second_sent)
    assert session.budget.used.get(BudgetResource.MODEL_RAW_BYTES, 0) == 0
    assert redelivery["windows"] == first["windows"]
    assert session.budget.used[BudgetResource.EVIDENCE_ACCESS] == used
    session.confirm_working_set("llm:success", second_sent)
    assert session.budget.used[BudgetResource.MODEL_RAW_BYTES] == len(b"valid historical bytes")
    session.budget.limits[BudgetResource.EVIDENCE_ACCESS] = ACCESS_LIMITS[
        BudgetResource.EVIDENCE_ACCESS
    ]
    assert not session.delivered_answer_receipts(receipt)
    other_input = read(other, source.observation_id, 0, 22)
    other_receipt = other_input["windows"][0]["receipt_id"]
    other.delivered(other_input, "llm:other")
    assert not other.delivered_answer_receipts(receipt)
    read(session, source.observation_id, 0, 5)
    session.discard_feedback()
    assert not session._pending and receipt in session.receipts and other_receipt in other.receipts
    events = [event["payload"] for event in session.access_events()
              if event["kind"] == "evidence_window_delivered"]
    assert [row["invocation"] for row in events] == ["llm:success", "llm:other"]


def test_identical_window_bytes_are_new_for_each_observation_until_delivered(archive):
    record, open_access, _, _ = archive
    data = (b"No matching route in this view. " * 5)[:146]
    first = record("obs:10.10.10.0/24", data)
    second = record("obs:10.20.20.0/24", data)
    assert first.raw_output_refs[0].digest == second.raw_output_refs[0].digest
    session = open_access(actor="assignment:one")

    def stage(observation):
        action = EvidenceAction.model_validate({
            "operation": "restore", "observation_ids": [observation.observation_id],
            "stream": "stdout", "byte_range": [0, len(data)],
        })
        novel = session.execute(action)
        feedback = session.take_feedback()
        assert feedback["status"] == "OK"
        return novel, feedback

    novel, dropped = stage(first)
    assert novel
    novel, delivered = stage(first)
    assert novel
    assert dropped["windows"][0]["receipt_id"] != delivered["windows"][0]["receipt_id"]
    session.delivered(delivered, "first-dispatch")
    assert stage(first)[0] is False

    novel, delivered = stage(second)
    assert novel
    session.delivered(delivered, "second-dispatch")
    assert stage(second)[0] is False
    receipts = list(session.receipts.values())
    assert len(receipts) == 2 and receipts[0].slice_digest == receipts[1].slice_digest
    assert receipts[0].observation_id != receipts[1].observation_id


def test_working_set_cannot_carry_between_assignments_or_cases(archive):
    record, open_access, store, case = archive
    row = record("obs:shared", b"shared archive observation")
    first = open_access(actor="assignment:one")
    second = open_access(actor="assignment:two")
    for access in (first, second):
        access.epochs = ContextEpochs(config_epoch="old")
    feedback = read(first, row.observation_id, 0, 24)
    send(first, "first", feedback)
    [window] = working_set.select_working_set(first, [])
    assert first.confirmed_stdout_receipt(window["receipt_id"]) is not None
    assert not working_set.select_working_set(second, [])
    assert not second.delivered_answer_receipts(window["receipt_id"])
    assert second.confirmed_stdout_receipt(window["receipt_id"]) is None
    other = read(second, row.observation_id, 0, 24)
    send(second, "second", other)
    [own_window] = working_set.select_working_set(second, [])
    assert own_window["slice_digest"] == window["slice_digest"]
    assert own_window["receipt_id"] != window["receipt_id"]

    another_case = case.model_copy(update={"case_id": "case:another"})
    with store.transaction() as tx:
        tx.create(another_case)
    first.case = lambda: another_case
    assert working_set.select_working_set(first, []) == []
    assert not first.delivered_answer_receipts(window["receipt_id"])
    assert first.confirmed_stdout_receipt(window["receipt_id"]) is None


def test_working_set_preserves_each_authorized_stream_without_granting_answer_basis(archive):
    record, open_access, _, _ = archive
    row = record("obs:streams", b"route selected", stderr=b"operator notice")
    access = open_access()
    access.epochs = ContextEpochs(config_epoch="old")
    for stream in ("stdout", "stderr"):
        feedback = perform(access, operation="restore", observation_ids=[row.observation_id],
                           stream=stream, byte_range=(0, 12))
        send(access, stream, feedback)
    windows = working_set.select_working_set(access, [])
    assert [window["stream"] for window in windows] == ["stdout", "stderr"]
    assert access.delivered_answer_receipts(row.observation_id) == (f"receipt:{windows[0]['receipt_id']}",)


@pytest.mark.parametrize("capacity", [12, 25])
def test_joint_acquisition_orders_same_tier_by_recency_size_and_stable_key(archive, capacity):
    record, open_access, _, _ = archive
    for source, body in (("old", b"older"), ("fresh", b"fresh material"), ("recall", b"recall")):
        record("obs:" + source, body)
    access = open_access()
    access.epochs = ContextEpochs(config_epoch="old")
    send(access, "prior", read(access, "obs:old", 0, 5))
    fresh = read(access, "obs:fresh", 0, 14) | {"_projection_source": "TOOL_RESULT"}
    recall = read(access, "obs:recall", 0, 6)
    access.raw_turn_bytes = capacity
    windows = working_set.select_working_set(access, [recall, fresh])
    if capacity == 12:
        assert [(row["observation_id"], row["end_byte"]) for row in windows] == [
            ("obs:recall", 6), ("obs:fresh", 6),
        ]
        assert not recall.get("undelivered_ranges")
        assert fresh["undelivered_ranges"] == [[6, 14]]
        assert fresh["code"] == "WORKING_SET_CAPACITY"
    else:
        assert [(row["observation_id"], row["end_byte"]) for row in windows] == [
            ("obs:old", 5), ("obs:recall", 6), ("obs:fresh", 14),
        ]
        assert not fresh.get("undelivered_ranges") and not recall.get("undelivered_ranges")


def test_topology_binding_uses_confirmed_ranges_and_current_raw_permission(archive, monkeypatch):
    record, open_access, store, case = archive
    row = record("obs:discovery", b"first\nunseen\nlast\n")
    access = open_access(actor="scoping")
    access.epochs = ContextEpochs(config_epoch="old")
    first = read(access, row.observation_id, 0, 6)
    assert access.delivered_answer_receipts(row.observation_id) == ()
    [window] = send(access, "first", first)
    span = cite(access, window["receipt_id"])
    tail = read(access, row.observation_id, 13, 18)
    send(access, "tail", tail)

    with monkeypatch.context() as patch:
        def forbid_scan(*_args, **_kwargs):
            pytest.fail("Discovery source binding read the archive")

        patch.setattr(type(store.raw_outputs(case.case_id)), "read_capture", forbid_scan)
        patch.setattr(type(store.raw_outputs(case.case_id)), "read_range", forbid_scan)
        before = access.budget.used.copy()
        refs = access.delivered_answer_receipts(row.observation_id)
        receipts = [access.confirmed_stdout_receipt(ref) for ref in refs]
        assert sorted((item.start, item.end) for item in receipts) == [(0, 6), (13, 18)]
        assert all(item.blob_digest == row.raw_output_refs[0].digest for item in receipts)
        assert access.resolve_span(span.span_id, "basis_refs[0]", delivered=True) == (span, row)
        assert access.permits_topology_window(span.observation_id, span.blob_digest)
        assert access.budget.used == before

    other = open_access(actor="other")
    other.epochs = access.epochs
    assert other.delivered_answer_receipts(row.observation_id) == ()
    access.epochs = ContextEpochs(config_epoch="new")
    assert access.delivered_answer_receipts(row.observation_id) == ()
    access.epochs = other.epochs
    access.permits_raw = lambda *_: False
    assert access.delivered_answer_receipts(row.observation_id) == ()
    access.permits_raw = None
    evidence_id = f"ev:{row.observation_id}:raw-cli"
    with store.transaction() as tx:
        tx.append_evidence(EvidenceRecord(
            evidence_id=evidence_id, observation_id=row.observation_id, case_id=case.case_id,
            subject_key=row.observation_id, fact={"kind": "raw_cli"},
            coverage=Coverage(domain=row.observation_id, completeness="PARTIAL", negative_proof="OPEN_WORLD"),
            version=VersionAnchor(observed_at=row.collected_at),
            origin="OBSERVED_STATE", parser_version="fixture",
        ))
        tx.mark_evidence_invalid(case.case_id, evidence_id, "Revoked")
    assert not access.permits_topology_window(row.observation_id, row.raw_output_refs[0].digest)
    assert not access.permits_topology_window(span.observation_id, span.blob_digest)
    assert access.topology_raw_observation(span.span_id) is None


def test_quote_requires_unique_confirmed_bytes_and_charges_scans(archive):
    from anthill.evidence.excerpts import EvidenceQuote

    record, open_access, store, case = archive
    body = ("same\n界面 active\nsame\nunseen suffix\n").encode()
    oid = record("obs:quote", body).observation_id
    access = open_access()
    access.epochs = ContextEpochs(config_epoch="old")
    key = BudgetResource.ARCHIVE_SCAN_BYTES
    window = read(access, oid, 0, body.index(b"unseen"))

    def locate(text):
        return access.quote_span(EvidenceQuote(source=oid, quote=text), "basis_refs[0]")

    with pytest.raises(ContractViolation, match="QUOTE_NOT_DELIVERED"):
        locate("same")
    send(access, "confirmed", window)
    raw_before = access.budget.used[BudgetResource.MODEL_RAW_BYTES]
    scan_before = access.budget.used[key]
    for text, code in [("same", "QUOTE_AMBIGUOUS"), ("ACTIVE", "QUOTE_NOT_FOUND"),
                       ("unseen", "QUOTE_NOT_FOUND")]:
        with pytest.raises(ContractViolation, match=code):
            locate(text)
    span = locate("界面 active")
    assert body[span.start_byte:span.end_byte].decode() == "界面 active"
    assert access.budget.used[key] - scan_before == 4 * len(body)
    assert access.budget.used[BudgetResource.MODEL_RAW_BYTES] == raw_before
    with store.transaction(write=False) as tx:
        assert tx.span(case.case_id, span.span_id) is None
    access.discard_staged_spans()
    with pytest.raises(ValidationError):
        EvidenceQuote(source=oid, quote="same", stream="stderr")
    access.epochs = ContextEpochs(config_epoch="changed")
    with pytest.raises(ContractViolation):
        locate("界面 active")


def test_quote_contiguous_receiver_coverage_and_utf8_byte_limit(archive):
    from anthill.evidence.excerpts import EvidenceQuote

    record, open_access, _, _ = archive
    body = ("é" * 1024 + "!").encode()
    oid = record("obs:limit", body).observation_id
    access = open_access()
    access.epochs = ContextEpochs(config_epoch="old")
    for start, end in ((0, 1024), (1026, 2049)):
        send(access, f"send-{start}", read(access, oid, start, end))
    quote = EvidenceQuote(source=oid, quote="é" * 1024)
    with pytest.raises(ContractViolation, match="QUOTE_NOT_FOUND"):
        access.quote_span(quote, "basis")
    send(access, "bridge", read(access, oid, 1024, 1026))
    span = access.quote_span(quote, "basis")
    assert (span.start_byte, span.end_byte) == (0, 2048)
    with pytest.raises(ContractViolation, match="QUOTE_INVALID_LENGTH"):
        access.quote_span(EvidenceQuote(source=oid, quote=quote.quote + "!"), "basis")
    other = open_access(actor="other-assignment")
    other.epochs = access.epochs
    with pytest.raises(ContractViolation, match="QUOTE_NOT_DELIVERED"):
        other.quote_span(quote, "basis")


def test_default_first_read_and_explicit_stream_selection(archive):
    record, open_access, _, _ = archive
    oid = record("obs:bounded", b"x" * 4300).observation_id
    access = open_access()
    first = perform(access, operation="restore", observation_ids=[oid])
    assert [(row["start_byte"], row["end_byte"]) for row in first["windows"]] == [
        (0, 4096), (4096, 4300),
    ]
    excerpt = read(access, oid, 1, 4299)
    assert [(row["start_byte"], row["end_byte"]) for row in excerpt["windows"]] == [
        (1, 4097), (4097, 4299),
    ]
    assert read(access, oid, 0, 4301)["code"] == "RAW_OUTPUT_INVALID_RANGE"
    other = record("obs:streams", b"output", stderr=b"error").observation_id
    assert (
        perform(access, operation="restore", observation_ids=[other])["code"]
        == "EVIDENCE_STREAM_AMBIGUOUS"
    )
    assert (
        perform(access, operation="restore", observation_ids=[other], stream="stderr")["windows"][0][
            "text"
        ]
        == "error"
    )


def test_wire_delivery_is_independent_by_capture_stream_actor_and_completeness(archive):
    record, open_access, _, _ = archive
    data = "AéB".encode()
    source = record("obs:paired", data, stderr=data)
    truncated = record("obs:truncated", data, truncated=True)
    sender = open_access(actor="gda")
    verifier = open_access(actor="hva")

    def wire(access, observation, windows=()):
        payload = {"context_pack": {"observation_summary": [observation.model_dump(mode="json")]},
                   "evidence_working_set": windows}
        access.annotate_wire(payload, ())
        import json
        from anthill.workbench.projection import project_request

        [message] = project_request([{"role": "user"}], payload)
        [item] = json.loads(message["content"])["context_pack"]["materials"]
        return item.get("streams", {"stdout": item} if "captured_bytes" in item else {})

    send(sender, "gda:stdout", read(sender, source.observation_id, 0, len(data)))
    pending = perform(sender, operation="restore", observation_ids=[source.observation_id],
                      stream="stderr", byte_range=(0, len(data)))["windows"]
    streams = wire(sender, source, pending)
    assert streams["stdout"]["availability"] == "RETRIEVABLE"
    assert streams["stderr"]["coverage"] == "FULL"
    assert all(row["availability"] == "RETRIEVABLE" for row in wire(verifier, source).values())
    assert not verifier.receipts
    partial = read(sender, truncated.observation_id, 0, len(data))
    assert wire(sender, truncated, partial["windows"])["stdout"]["coverage"] == "PARTIAL"
    head = read(verifier, source.observation_id, 0, 1)
    tail = read(verifier, source.observation_id, 1, len(data))
    assert wire(verifier, source, head["windows"])["stdout"]["coverage"] == "PARTIAL"
    assert wire(verifier, source, head["windows"] + tail["windows"])["stdout"]["coverage"] == "FULL"
    verifier.permits_observation = lambda _: False
    assert not wire(verifier, source)


def _dispatched(session, invocation):
    return next(
        event["payload"] for event in reversed(session.access_events())
        if event["kind"] == "evidence_working_set_dispatched" and event["payload"]["invocation"] == invocation
    )


def test_coverage_principal_is_role_or_assignment():
    assert coverage_principal("diagnosis.generalized:one") != coverage_principal("diagnosis.general:one")
    assert coverage_principal("diagnosis:general:one") != coverage_principal("diagnosis:general:two")
    assert coverage_principal("diagnosis.general:aaaa") == "diagnosis:general"
    assert coverage_principal("diagnosis.general:bbbb") == "diagnosis:general"
    assert coverage_principal("assignment:one") != coverage_principal("assignment:two")
    assert coverage_principal("diagnosis.scoping:d1") != coverage_principal("diagnosis.scoping:d2")


def test_confirmed_13396_handoff_reproject_does_not_recharge(archive):
    record, open_access, _, _ = archive
    data = b"H" * 13396
    source = record("obs:handoff", data)
    stores = {}
    first = open_access(
        actor="diagnosis.general:0",
        coverage=stores.setdefault(coverage_principal("diagnosis.general:0"), {}),
    )
    send(first, "diagnosis:0", *restore_span(first, source.observation_id, len(data)))
    billed = _dispatched(first, "diagnosis:0")
    assert billed["charged_bytes"] == 13396
    assert billed["reprojected_bytes"] == 0
    replay = open_access(
        actor="diagnosis.general:1",
        coverage=stores.setdefault(coverage_principal("diagnosis.general:1"), {}),
        budget=first.budget,
    )
    send(replay, "diagnosis:1", *restore_span(replay, source.observation_id, len(data)))
    follow = _dispatched(replay, "diagnosis:1")
    assert follow["raw_bytes"] == 13396
    assert follow["reprojected_bytes"] == 13396
    assert follow["unconfirmed_at_dispatch_bytes"] == 0
    assert follow["charged_bytes"] == 0
    assert replay.budget.used[BudgetResource.MODEL_RAW_BYTES] == 13396


def test_confirmed_range_is_not_recharged_across_same_principal_instances(archive):
    record, open_access, _, _ = archive
    data = b"0123456789abcdefghij"
    source = record("obs:first-delivery", data)
    coverage = {}
    first = open_access(actor="diagnosis.general:one", coverage=coverage)
    windows = send(first, "gda:0", read(first, source.observation_id, 0, 10))
    billed = _dispatched(first, "gda:0")
    assert billed["charged_bytes"] == 10
    assert billed["reprojected_bytes"] == 0
    assert first.budget.used[BudgetResource.MODEL_RAW_BYTES] == 10

    replay = open_access(actor="diagnosis.general:two", coverage=coverage, budget=first.budget)
    again = send(replay, "gda:1", read(replay, source.observation_id, 0, 10))
    follow = _dispatched(replay, "gda:1")
    assert [window["text"] for window in again] == [window["text"] for window in windows]
    assert follow["raw_bytes"] == 10
    assert follow["reprojected_bytes"] == 10
    assert follow["charged_bytes"] == 0
    assert follow["unconfirmed_at_dispatch_bytes"] == 0
    assert replay.budget.used[BudgetResource.MODEL_RAW_BYTES] == 10
    preview = replay.preview_first_delivery_remaining(again)
    assert preview is None  # Unlimited balances serialize as JSON null.


def test_overlap_charges_only_the_new_range(archive):
    record, open_access, _, _ = archive
    data = b"0123456789abcdefghij"
    oid = record("obs:overlap", data).observation_id
    session = open_access()
    send(session, "first", read(session, oid, 0, 10))
    send(session, "overlap", read(session, oid, 5, 15))
    billed = _dispatched(session, "overlap")
    assert billed["raw_bytes"] == 10
    assert billed["reprojected_bytes"] == 5
    assert billed["charged_bytes"] == 5
    assert session.budget.used[BudgetResource.MODEL_RAW_BYTES] == 15


def test_coverage_is_not_inherited_across_roles_or_assignments(archive):
    record, open_access, _, _ = archive
    data = b"independent principal bytes"
    oid = record("obs:cross-principal", data).observation_id
    stores = {}
    gda = open_access(actor="diagnosis.general:a", coverage=stores.setdefault("diagnosis:general", {}))
    send(gda, "gda", read(gda, oid, 0, len(data)))
    hva = open_access(
        actor="assignment:one", coverage=stores.setdefault("assignment:one", {}),
        budget=gda.budget,
    )
    send(hva, "hva", read(hva, oid, 0, len(data)))
    other = open_access(
        actor="assignment:two", coverage=stores.setdefault("assignment:two", {}),
        budget=gda.budget,
    )
    send(other, "hva-2", read(other, oid, 0, len(data)))
    assert gda.budget.used[BudgetResource.MODEL_RAW_BYTES] == 3 * len(data)
    assert _dispatched(hva, "hva")["charged_bytes"] == len(data)
    assert _dispatched(other, "hva-2")["charged_bytes"] == len(data)


def test_unconfirmed_retry_and_release_settle_first_delivery_once(archive):
    record, open_access, _, _ = archive
    data = b"retry this exact window"
    oid = record("obs:retry", data).observation_id
    session = open_access()
    prepared = read(session, oid, 0, len(data))
    first = working_set.select_working_set(session, [dict(prepared)])
    session.dispatch_working_set("llm:failed", first)
    assert session.budget.used.get(BudgetResource.MODEL_RAW_BYTES, 0) == 0
    session.release_working_set()
    assert session.budget.used.get(BudgetResource.MODEL_RAW_BYTES, 0) == 0
    second = working_set.select_working_set(session, [dict(prepared)])
    session.dispatch_working_set("llm:success", second)
    session.confirm_working_set("llm:success", second)
    assert session.budget.used[BudgetResource.MODEL_RAW_BYTES] == len(data)
    session.dispatch_working_set("llm:repeat", second)
    session.confirm_working_set("llm:repeat", second)
    assert session.budget.used[BudgetResource.MODEL_RAW_BYTES] == len(data)
    assert _dispatched(session, "llm:repeat")["charged_bytes"] == 0


def test_settlement_restore_requires_own_current_exact_coverage(archive):
    record, access, store, case = archive
    oid = "obs:settlement"
    raw = b"Local route absent from the selected table.\nFurther capture details.\n"
    record(oid, raw)
    gda, scoping = access(), access(actor="diagnosis.scoping")
    gda.epochs = scoping.epochs = ContextEpochs(config_epoch="old")
    end = raw.index(b"\n") + 1
    request = EvidenceAction.model_validate({
        "operation": "restore", "observation_ids": [oid], "stream": "stdout",
        "byte_range": [0, end],
    })
    send(scoping, "scoping", read(scoping, oid, 0, end))
    with pytest.raises(ContractViolation, match="SETTLEMENT_RANGE_NOT_DELIVERED"):
        gda.require_confirmed_restore(request.root)

    [window] = send(gda, "received", read(gda, oid, 0, end))
    gda.release_working_set()
    gda.require_confirmed_restore(request.root)
    assert gda.delivered_span(window["evidence_ref"])
    broader = request.root.model_copy(update={"byte_range": (0, len(raw))})
    with pytest.raises(ContractViolation, match="SETTLEMENT_RANGE_NOT_DELIVERED"):
        gda.require_confirmed_restore(broader)

    recovery = read(gda, oid, 0, end)
    [restored] = working_set.select_working_set(gda, [recovery], confirmed_only=True)
    assert restored["evidence_ref"] == window["evidence_ref"]
    assert restored["text"] == raw[:end].decode()
    gda.permits_observation = lambda _: False
    with pytest.raises(PermissionDenied):
        gda.require_confirmed_restore(request.root)
    assert not working_set.select_working_set(gda, [read(gda, oid, 0, end)], confirmed_only=True)

    gda.permits_observation = None
    with store.transaction() as tx:
        tx.append_evidence(EvidenceRecord(
            evidence_id=f"ev:{oid}:raw-cli", case_id=case.case_id, observation_id=oid,
            subject_key="CE", origin="EXPLICIT_CONFIG",
            coverage=Coverage(domain=oid, completeness="PARTIAL", negative_proof="OPEN_WORLD"),
            version=VersionAnchor(observed_at=datetime.now(UTC)), parser_version="fixture",
            fact={"kind": "raw_cli"},
        ))
        tx.mark_evidence_invalid(case.case_id, f"ev:{oid}:raw-cli", "superseded")
    with pytest.raises(ContractViolation, match="SETTLEMENT_CAPTURE_UNAVAILABLE"):
        gda.require_confirmed_restore(request.root)
    assert not gda.delivered_span(window["evidence_ref"])


def test_empty_literal_search_reuse_requires_full_confirmed_scope_and_current_authority(archive):
    record, access, _, _ = archive
    oid = "obs:empty"
    other = "obs:other"
    truncated = "obs:truncated"
    long = "obs:paginated"
    raw = b"0.0.0.0/0 via 192.0.2.1\n114.0.0.0/8 via 192.0.2.2\n"
    record(oid, raw)
    record(other, b"114.114.114.114 via 192.0.2.3\n")
    record(truncated, raw, truncated=True)
    record(long, b"x" * 66000)
    session = access()
    session.epochs = ContextEpochs(config_epoch="old")
    args = {"operation": "search", "observation_ids": [oid], "stream": "stdout", "query": "114.114"}

    def confirm(result, invocation):
        assert not send(session, invocation, result)
        session.delivered(result, invocation)

    first = perform(session, **args)
    assert first["status"] == "OK" and first["matches"] == []
    second = perform(session, **args)
    assert second["status"] == "OK"  # An undispatched result does not establish feedback delivery.
    confirm(second, "zero")
    send(session, "later")
    before = dict(session.budget.used)
    reused = perform(session, **args)
    assert reused["status"] == "REUSED_QUERY" and not reused["new_knowledge"]
    assert session.budget.used[BudgetResource.ARCHIVE_SCAN_BYTES] == before[BudgetResource.ARCHIVE_SCAN_BYTES]
    assert session.receipts == {}

    assert perform(session, **args, byte_range=(0, len(raw) - 1))["status"] == "OK"
    assert perform(session, **{**args, "query": "0.0.0.0"})["windows"]
    assert perform(session, **{**args, "observation_ids": [other]})["windows"]
    for ids in ([oid, other], [truncated], [long]):
        query = {**args, "observation_ids": ids}
        partial = perform(session, **query)
        assert partial["matches"] == [] and "query_ref" not in partial
        confirm(partial, "partial:" + ids[0])
        assert perform(session, **query)["status"] != "REUSED_QUERY"
    sibling = access(actor="diagnosis.scoping")
    sibling.epochs = session.epochs
    assert perform(sibling, **args)["status"] == "OK"

    session.epochs = ContextEpochs(config_epoch="new")
    assert perform(session, **args)["status"] != "REUSED_QUERY"
    session.permits_observation = lambda _: False
    assert perform(session, **args)["status"] == "REJECTED"
    session.epochs = ContextEpochs(config_epoch="old")
    session.permits_observation = None
    failed = {**args, "byte_range": (0, len(raw) + 1)}
    assert perform(session, **failed)["status"] == "REJECTED"
    assert perform(session, **failed)["status"] == "REJECTED"


def test_scp_grace_is_receiver_local_and_only_used_under_pressure(archive):
    record, open_access, _, _ = archive
    for name in ("decision", "associated", "background", "recent", "pending"):
        record("obs:" + name, b"line")
    access = open_access()
    other = open_access(actor="assignment:other")
    access.epochs = other.epochs = ContextEpochs(config_epoch="old")
    send(access, "initial", *(read(access, "obs:" + name, 0, 4)
                             for name in ("decision", "associated", "background")))
    for i in range(5):
        assert len(send(access, f"idle:{i}")) == 3
    send(access, "explore", read(access, "obs:recent", 0, 4))
    for i in range(6):
        send(other, f"other:{i}")
    access.raw_turn_bytes = 12
    pending = read(access, "obs:pending", 0, 4)
    options = dict(decision_refs={"obs:decision"}, associated_refs={"obs:associated"})
    selected = working_set.select_working_set(access, [pending], **options)
    assert {x["observation_id"] for x in selected} == {"obs:decision", "obs:recent", "obs:pending"}
    access.dispatch_working_set("pressure", selected)
    omitted = access.access_events()[-1]["payload"]["omitted_windows"]
    tiers = {x["observation_id"]: x["priority_keys"][0][0] for x in omitted}
    assert tiers == {"obs:associated": 3, "obs:background": 4}
    access.release_projection()
    assert len(access.receipts) == 4  # planning/sending is not confirmation


def test_scp_pending_is_subtracted_only_after_confirmation_and_keeps_utf8(archive):
    record, open_access, _, _ = archive
    data = "abc界def".encode()
    record("obs:pending", data)
    access = open_access()
    access.epochs = ContextEpochs(config_epoch="old")
    primary = read(access, "obs:pending", 0, len(data))
    access.raw_turn_bytes = 5
    planned = working_set.select_working_set(access, [primary])
    assert [(w["start_byte"], w["end_byte"]) for w in planned] == [(0, 3)]
    access.dispatch_working_set("no-ack", planned)
    access.release_projection()
    assert not access.receipts
    assert [(w["start_byte"], w["end_byte"]) for w in send(access, "first-ack")] == [(0, 3)]
    assert [(w["start_byte"], w["end_byte"]) for w in send(access, "second-ack")] == [(3, 8)]
    assert [(w["start_byte"], w["end_byte"]) for w in send(access, "last-ack")] == [(8, 9)]
    assert access.budget.used[BudgetResource.MODEL_RAW_BYTES] == len(data)


def test_scp_closing_uses_only_unoccupied_capacity_and_current_delivered_basis(archive):
    record, open_access, _, _ = archive
    for name in ("active", "former", "unknown", "independent"):
        record("obs:" + name, b"same")
    access = open_access()
    access.epochs = ContextEpochs(config_epoch="old")
    [former] = send(access, "formerly-visible", read(access, "obs:former", 0, 4))
    access.raw_turn_bytes = 4
    [active] = send(access, "pressure", read(access, "obs:active", 0, 4))
    assert former["receipt_id"] in access.receipts
    [still] = working_set.select_working_set(access, [], terminal=True,
                                      decision_refs=("obs:former", "obs:unknown"))
    assert still["receipt_id"] == active["receipt_id"]
    access.raw_turn_bytes = 8
    rows = working_set.select_working_set(access, [], terminal=True, decision_refs=("obs:former", "obs:unknown"))
    assert {x["receipt_id"] for x in rows} == {active["receipt_id"], former["receipt_id"]}
    # Unrelated, byte-identical observation is a separate receipt, never aliases the former.
    rows = send(access, "separate", read(access, "obs:independent", 0, 4))
    assert {x["observation_id"] for x in rows} == {"obs:active", "obs:independent"}
    assert len({x["receipt_id"] for x in rows}) == 2


def test_scp_capacity_choice_and_wire_order_are_stable_under_permutation(archive):
    record, open_access, _, _ = archive
    for name in ("z", "b", "a"):
        record("obs:" + name, b"same")
    access = open_access()
    access.epochs = ContextEpochs(config_epoch="old")
    feedback = tuple(read(access, "obs:" + name, 0, 4) for name in ("z", "b", "a"))
    access.raw_turn_bytes = 8
    for current in (feedback, feedback[::-1]):
        rows = working_set.select_working_set(access, [dict(item) for item in current])
        assert [row["observation_id"] for row in rows] == ["obs:a", "obs:b"]
        access.release_projection()


def test_scp_rank_keeps_counter_report_authority_separate_from_raw_capacity(archive):
    from anthill.workbench.working_set import projection_basis

    record, open_access, _, _ = archive
    for name in ("counter", "pending", "ordinary"):
        record("obs:" + name, b"same")
    access = open_access()
    access.epochs = ContextEpochs(config_epoch="old")
    old = send(access, "baseline", read(access, "obs:counter", 0, 4),
               read(access, "obs:ordinary", 0, 4))
    known = {w["observation_id"]: w["evidence_ref"] for w in old}
    graph = {
        "nodes": [{"kind": "evidence", "ref": known["obs:ordinary"]}],
        "relations": [{"relation": "REFUTES", "source": {"ref": known["obs:ordinary"]}}] * 100,
    }
    report = {"status": "REFUTED", "coverage": "FULL_MECHANISM", "execution_outcome": "COMPLETED",
              "material_refs": [known["obs:counter"]]}
    decisions, related = projection_basis({"cognition_graph": graph}, confirmed_counter_reports=[report])
    assert decisions == {known["obs:counter"]} and related == {known["obs:ordinary"]}
    pending = read(access, "obs:pending", 0, 4)
    access.raw_turn_bytes = 4
    [winner] = working_set.select_working_set(access, [pending], terminal=True, decision_refs=decisions, associated_refs=related)
    assert winner["observation_id"] == "obs:pending"
    access.dispatch_working_set("pressure", [winner])
    access.confirm_working_set("pressure", [winner])
    # The raw capacity loss does not remove the counter-report's independently delivered basis.
    access.resolve_span(known["obs:counter"], "report.basis_refs", delivered=True)


def test_retain_disjoint_and_adjacent_ranges_past_32k_until_actual_input_pressure(archive):
    record, open_access, _, _ = archive
    access = open_access()
    access.epochs = ContextEpochs(config_epoch="old")
    route = record("obs:route", b"A" * 4096 + b"B" * 2332)
    filler = record("obs:other", b"C" * (7 * 4096))
    send(access, "first", *restore_span(access, filler.observation_id, 7 * 4096),
         read(access, route.observation_id, 0, 4096))
    rows = send(access, "suffix", read(access, route.observation_id, 4096, 6428))
    assert sum(len(row["text"]) for row in rows) == 7 * 4096 + 6428
    assert [(row["start_byte"], row["end_byte"]) for row in rows
            if row["observation_id"] == route.observation_id] == [(0, 4096), (4096, 6428)]
    assert [r["text"] for r in send(access, "unchanged")] == [r["text"] for r in rows]
    limited = working_set.select_working_set(access, [], fits=lambda parts: len(parts) <= 1)
    access.dispatch_working_set("limited", limited)
    omitted = access.access_events()[-1]["payload"]["omitted_windows"]
    assert omitted and all(row["code"] == "MODEL_INPUT_CAPACITY" for row in omitted)
    access.confirm_working_set("limited", limited)
    restored = send(access, "recover", read(access, route.observation_id, 0, 4096),
                    read(access, route.observation_id, 4096, 6428))
    assert "".join(r["text"] for r in restored if r["observation_id"] == route.observation_id) == (
        "A" * 4096 + "B" * 2332
    )


def test_report_handoff_locates_confirmed_context_without_granting_receiver_citation(archive):
    record, access, _, _ = archive
    oid = "obs:report-source"
    record(oid, b"0123456789abcdef")
    record("obs:other", b"unrelated")
    hva, gda = access(actor="assignment:one"), access(actor="diagnosis.general:one")
    hva.epochs = gda.epochs = ContextEpochs(config_epoch="old")
    for start in range(1, 11):
        feedback = read(hva, oid, start, start + 1)
        hva.delivered(feedback, f"hva:{start}")
        if start == 2:
            middle = cite(hva, feedback["windows"][0]["receipt_id"])
    hva.delivered(read(hva, "obs:other", 0, 9), "other")
    read(hva, oid, 11, 16)  # prepared only
    gda.delivered(read(gda, oid, 10, 11), "gda:tail")

    locators = hva.confirmed_stdout_locators({oid})
    assert set(locators) == {(oid, i, i + 1) for i in range(1, 11)}
    assert not gda.stdout_coverage(oid, expected_digest="wrong")
    with pytest.raises(ReferenceIssue, match="EVIDENCE_SPAN_NOT_DELIVERED"):
        gda.resolve_span(middle.span_id, "anchor", delivered=True)
    gda.permits_observation = lambda _: False
    assert gda.prepare_handoff(oid, 3, start=2)[0]["status"] == "REJECTED"
    gda.permits_observation = None
    state = gda.prepare_handoff(oid, 3, start=2)
    with pytest.raises(ReferenceIssue, match="EVIDENCE_SPAN_NOT_DELIVERED"):
        gda.resolve_span(middle.span_id, "anchor", delivered=True)
    send(gda, "gda:middle", gda.revalidate_detached(state, "gda:middle")[0])
    assert gda.resolve_span(middle.span_id, "anchor", delivered=True)[0] == middle
    hva.permits_observation = lambda _: False
    assert not hva.confirmed_stdout_locators({oid})


@pytest.mark.parametrize("change", ["same", "denied", "stale", "digest"])
def test_role_window_reactivation_requires_new_grant_and_receipt(archive, change):
    record, open_access, _, _ = archive
    oid = "obs:previous"
    record(oid, b"local interface state", state_epoch="s1")
    windows = {}
    prior = open_access(actor="assignment:prior", windows=windows)
    prior.epochs = ContextEpochs(config_epoch="old", state_epoch="s1")
    [sent] = send(prior, "first", read(prior, oid, 0, 5))
    prior.release_working_set()
    assert set(windows) == {(oid, 0, 5)}
    current = open_access(actor="assignment:new", windows=windows)
    assert not current.receipts
    current.confirm_working_set("metadata-only", [])
    assert not current.receipts and set(windows) == {(oid, 0, 5)}
    if change != "stale":
        current.epochs = prior.epochs
    if change == "denied":
        current.permits_raw = lambda *_: False
    if change == "digest":
        windows[oid, 0, 5] = "0" * 64
    resumed = send(current, "second")
    if change == "same":
        [restored] = resumed
        assert restored["text"] == "local"
        assert restored["receipt_id"] != sent["receipt_id"]
    else:
        assert resumed == [] and not current.receipts


def test_empty_projection_keeps_residency_but_does_not_count_as_visibility(archive):
    record, open_access, _, _ = archive
    oid = "obs:resident"
    record(oid, b"local interface state", state_epoch="s1")
    windows = {}
    session = open_access(actor="assignment:current", windows=windows)
    session.epochs = ContextEpochs(config_epoch="old", state_epoch="s1")
    [sent] = send(session, "first", read(session, oid, 0, 5))
    assert session.confirm_working_set("metadata-only", []) == ()
    assert session.working_set.visible == ()
    assert set(windows) == {(oid, 0, 5)}
    [carried] = send(session, "carry")
    assert carried["receipt_id"] == sent["receipt_id"]
    assert _dispatched(session, "carry")["charged_bytes"] == 0

    session.permits_raw = lambda *_: False
    assert not send(session, "revoked")
    assert not windows
    assert not session.working_set.active


def test_only_matching_confirmed_ranges_retire_receiver_handoff(archive):
    record, open_access, _, _ = archive
    oid = "obs:partial-handoff"
    data = b"first middle last"
    record(oid, data, state_epoch="s1")
    session = open_access(actor="diagnosis.general:receiver")
    session.epochs = ContextEpochs(config_epoch="old", state_epoch="s1")
    digest = sha256(data).hexdigest()
    pending = {(oid, 0, None): digest}
    exact = {(oid, 2, 15): digest}
    windows = working_set.select_working_set(session, [read(session, oid, 6, 12)])
    session.dispatch_working_set("pending", windows)
    assert unread_handoffs(pending, coverage=session.stdout_coverage) == pending
    session.confirm_working_set("pending", windows)
    assert unread_handoffs(pending, coverage=session.stdout_coverage) == {
        (oid, 0, 6): digest, (oid, 12, len(data)): digest,
    }
    assert unread_handoffs(exact, coverage=session.stdout_coverage) == {
        (oid, 2, 6): digest, (oid, 12, 15): digest,
    }
    assert not unread_handoffs({(oid, 0, None): "0" * 64}, coverage=session.stdout_coverage)
    session.permits_raw = lambda *_: False
    assert not unread_handoffs(exact, coverage=session.stdout_coverage)
    session.permits_raw = None
    send(session, "finish", read(session, oid, 0, 6), read(session, oid, 12, len(data)))
    assert not unread_handoffs(pending, coverage=session.stdout_coverage)


def test_topology_delta_counts_delivery_not_candidate_queries():
    working = working_set.WorkingSet(None)
    view = {"nodes": [{"id": "device:ce", "attributes": {"label": "CE"}}]}
    assert working.topology_delta(view)
    assert working.topology_delta(view)
    assert not working.topology_delta({**view, "status": "OMITTED"}, confirm=True)
    assert working.topology_delta(view, confirm=True)
    assert not working.topology_delta({"node": view["nodes"][0]})
    assert working.topology_delta({"node": {"id": "device:ce", "attributes": {"label": "changed"}}})
    assert working_set.WorkingSet(None).topology_delta(view)
