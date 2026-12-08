from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from sqlite3 import IntegrityError

import pytest
from pydantic import ValidationError

from anthill.case.budget import BudgetLedger
from anthill.case.diagnosis_trace import DiagnosisTrace
from anthill.case.evidence_access import ACCESS_LIMITS, EvidenceAccess
from anthill.case.references import ReferenceIssue
from anthill.case.sqlite_store import DomainTransaction, SQLiteDomainStore
from anthill.contracts.case import CaseRecord, DiagnosisGoal, TaskContract
from anthill.contracts.context_pack import ContextEpochs
from anthill.contracts.enums import BudgetResource, ObservationStatus
from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.contracts.evidence import Coverage, EvidenceRecord, VersionAnchor
from anthill.contracts.evidence_access import EvidenceAction
from anthill.contracts.network import ReadRequest
from anthill.contracts.observations import ObservationRecord, RawOutputRef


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
            payload={"config_epoch": "old"}, truncated=truncated, raw_output_refs=tuple(refs),
        )
        with store.transaction() as tx:
            tx.append_observation(observation)
        return observation

    trace = DiagnosisTrace(case.case_id, store)

    def access(allowed=True, *, limits=None, remaining=60, actor="diagnosis"):
        return EvidenceAccess(
            store=store, case=lambda: case, actor=actor, allow_text=allowed, trace=trace,
            budget=BudgetLedger(dict(ACCESS_LIMITS) if limits is None else limits),
            epochs=ContextEpochs(config_epoch="new"), remaining_seconds=lambda: remaining,
            persist_budget=lambda _: None,
        )

    return record, access, store, case


def perform(session, **params):
    session.execute(EvidenceAction.model_validate(params))
    feedback = session.take_feedback()
    assert feedback is not None
    return feedback


def read(session, oid, start, end):
    return perform(session, operation="read", observation_ids=[oid], stream="stdout",
                   byte_range=(start, end))


def send(session, invocation, *feedbacks, terminal=False):
    windows = session.select_working_set(
        [dict(feedback) for feedback in feedbacks], terminal=terminal,
    )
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
        session.staged_spans_committed((ref,))
    finally:
        session.discard_staged_spans()
    with session.store.transaction(write=False) as tx:
        return tx.span(case_id, ref)


def test_rejected_read_audits_target_without_raw_content(archive):
    record, open_access, _, _ = archive
    record("obs:restricted", b"private raw content")
    session = open_access()
    session.permits_observation = lambda _: False
    feedback = read(session, "obs:restricted", 0, 5)
    assert feedback["code"] == "OBSERVATION_OUTSIDE_ASSIGNMENT"
    event = session.trace.events[-1]["payload"]
    assert event["observation_id_sha256"] == [sha256(b"obs:restricted").hexdigest()]
    assert "obs:restricted" not in str(event)
    assert "private raw content" not in str(event)
    assert "observation_id_sha256" not in feedback


def test_working_set_refreshes_only_explicit_ranges_and_retains_display_order(archive):
    record, open_access, _, _ = archive
    session = open_access()
    session.epochs = ContextEpochs(config_epoch="old")
    for index, device in enumerate(("CE", "CE2", "CE3")):
        record(f"obs:{index}", b"0123456789", device=device)
        send(session, f"collect:{index}", read(session, f"obs:{index}", 0, 10))
    feedback = read(session, "obs:0", 0, 10)
    assert feedback["status"] == "ALREADY_IN_CONTEXT" and not feedback.get("windows")
    for index in range(5):
        windows = send(session, f"followup:{index}", *([feedback] if not index else []))
        assert [row["observation_id"] for row in windows] == ["obs:0", "obs:1", "obs:2"]
    session.raw_turn_bytes = 20
    windows = send(session, "pressure")
    assert [row["observation_id"] for row in windows] == ["obs:0", "obs:2"]
    session.raw_turn_bytes = 30
    assert [row["observation_id"] for row in session.select_working_set([])] == ["obs:0", "obs:2"]
    assert session.delivered_answer_receipts("obs:1")
    recalled = read(session, "obs:1", 0, 10)
    assert recalled["status"] == "OK"
    windows = send(session, "recall", recalled)
    assert [row["observation_id"] for row in windows] == ["obs:0", "obs:2", "obs:1"]


@pytest.mark.parametrize("capacity, count", [(8192, 2), (16384, 4), (32768, 6)])
def test_working_set_byte_capacity_and_utf8(archive, capacity, count):
    record, open_access, _, _ = archive
    session = open_access()
    session.epochs = ContextEpochs(config_epoch="old")
    session.raw_turn_bytes = capacity
    for index in range(6):
        data = (f"{index}é" + "a").encode() * 1024
        oid = f"obs:{index}"
        record(oid, data)
        send(session, f"diag:{index}", read(session, oid, 0, len(data)))
    windows = session.select_working_set([])
    assert [row["observation_id"] for row in windows] == [
        f"obs:{index}" for index in range(6 - count, 6)
    ]
    assert sum(len(row["text"].encode()) for row in windows) == 4096 * count
    quota = BudgetResource.MODEL_RAW_BYTES
    before = session.budget.used[quota]
    session.budget.limits[quota] = before + count * 4096
    session.dispatch_working_set("dispatch", windows)
    assert session.select_working_set([]) == []
    assert session.budget.used[quota] - before == count * 4096


@pytest.mark.parametrize("length", [2048, 2049, 2832, 4096])
def test_working_set_has_no_per_window_threshold(archive, length):
    record, open_access, store, case = archive
    data = b"x" * length
    row = record("obs:sized", data)
    session = open_access()
    session.epochs = ContextEpochs(config_epoch="old")
    send(session, "first", read(session, row.observation_id, 0, length))
    [window] = session.select_working_set([])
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
    assert EvidenceAccess.merge_ranges([(row["start_byte"], row["end_byte"]) for row in sent]) == [[0, 12]]
    assert sum(len(row["text"].encode()) for row in sent) == 12
    deliveries = [row["payload"] for row in session.trace.events if row["kind"] == "evidence_window_delivered"]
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
    windows = session.select_working_set([])
    assert len(windows) == 2
    after = session.budget.used[BudgetResource.ARCHIVE_SCAN_BYTES]
    assert after - before == 2 * len(text) + 1

    session.permits_raw = lambda row, _: row.observation_id == "obs:valid"
    assert [row["observation_id"] for row in session.select_working_set([])] == ["obs:valid"]
    assert not session.delivered_answer_receipts("obs:revoked")
    session.permits_raw = None
    raw = BudgetResource.MODEL_RAW_BYTES
    usage = session.budget.used[raw]
    prepared = session.select_working_set([])
    session.permits_raw = lambda row, _: row.observation_id == "obs:valid"
    with pytest.raises(PermissionDenied, match="RAW_CAPTURE_OUTSIDE_ASSIGNMENT"):
        session.dispatch_working_set("revoked-after-preparation", prepared)
    assert session.budget.used[raw] == usage
    session.permits_raw = None
    session.budget.limits[raw] = 0
    assert session.select_working_set([]) == []
    session.budget.limits[raw] = ACCESS_LIMITS[raw]
    scan = BudgetResource.ARCHIVE_SCAN_BYTES
    session.budget.limits[scan] = session.budget.used[scan]
    assert session.select_working_set([]) == []
    session.budget.limits[scan] = ACCESS_LIMITS[scan]
    read_output = store.read_raw_output

    def corrupt(case, observation_id, stream, **options):
        if observation_id == "obs:revoked":
            raise ContractViolation("RAW_OUTPUT_CORRUPT")
        return read_output(case, observation_id, stream, **options)

    monkeypatch.setattr(store, "read_raw_output", corrupt)
    assert [row["observation_id"] for row in session.select_working_set([])] == ["obs:valid"]
    assert not session.delivered_answer_receipts("obs:revoked")
    assert any(row["payload"].get("code") == "RAW_OUTPUT_CORRUPT"
               for row in session.trace.events if row["kind"] == "evidence_carry_revalidated")


def test_detached_feedback_preserves_each_window_until_delivery(archive):
    record, open_access, _, _ = archive
    record("obs:first", b"first substantive result")
    record("obs:second", b"second substantive result")
    session = open_access()
    states = []
    for oid in ("obs:first", "obs:second"):
        assert session.execute(EvidenceAction.model_validate({"operation": "read", "observation_ids": [oid],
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
    session.execute(EvidenceAction.model_validate({"operation": "read", "observation_ids": ["obs:first"],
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
    assert session.execute(EvidenceAction.model_validate({"operation": "read", "observation_ids": ["obs:first"],
        "stream": "stdout", "byte_range": [0, 5]}))
    state = session.detach_feedback()
    identity = state[0]["windows"][0]["receipt_id"]
    assert not session.execute(EvidenceAction.model_validate({"operation": "read", "observation_ids": ["obs:missing"],
        "stream": "stdout", "byte_range": [0, 5]}))
    assert session.rejection_code is not None
    assert identity not in session.receipts
    send(session, "scoping:2", session.revalidate_detached(state)[0])
    assert identity in session.receipts


def test_inventory_paginates_committed_historical_sources(archive):
    record, open_access, _, _ = archive
    for index in range(14):
        record(f"obs:{index}", b"valid stream")
    session = open_access(False)
    filters = {"operation": "list_observations", "device": "ce", "stream": "stdout",
               "capability": "READ_DEVICE_CONFIG"}
    first = perform(session, **filters)
    second = perform(session, **filters, cursor=first["next_cursor"])
    assert len(first["observations"]) == 12 and len(second["observations"]) == 2
    assert second["observations"][-1]["epoch_match"] == "HISTORICAL"
    assert second["next_cursor"] is None
    assert perform(session, **(filters | {"device": "ISP"}),
                   cursor=first["next_cursor"])["code"] == "EVIDENCE_CURSOR_MISMATCH"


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


def test_invalid_utf8_structure_pages_do_not_skip_or_grant_receipts(archive):
    record, open_access, _, _ = archive
    data = b"router bgp 65000\n description " + b"\xff" * 9000 + b"\n!\n"
    record("obs:invalid", data)
    session = open_access()
    query = dict(operation="select_structure", observation_ids=["obs:invalid"], stream="stdout",
                 kind="config_block", anchor_byte=0)
    cursor, position = None, 0
    while True:
        response = perform(session, **query, cursor=cursor)
        assert response["status"] == "OK"
        window = response["windows"][0]
        assert window["start_byte"] == position
        position = window["end_byte"]
        assert position > window["start_byte"]
        assert window["receipt_id"] is None and window["text_lossy"] is True
        session.delivered(response, "test")
        assert not session.receipts
        cursor = response["next_cursor"]
        if cursor is None:
            break
    assert position == data.index(b"!\n")


def test_legacy_span_identity_reused_only_after_authorized_delivery(archive):
    from hashlib import sha256
    from json import dumps

    from anthill.contracts.evidence_access import EvidenceSpan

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
    assert cite(session, receipt).span_id == legacy_id
    with store.transaction(write=False) as tx:
        assert len(tx.spans(case.case_id)) == 1
    denied = open_access(actor="denied")
    denied.permits_raw = lambda *_: False
    assert perform(denied, operation="inspect", ref=legacy_id)["status"] == "REJECTED"
    with pytest.raises(ContractViolation, match="EVIDENCE_WINDOW_NOT_DELIVERED"):
        cite(denied, receipt)


def test_conflicting_legacy_span_source_is_rejected(archive):
    from hashlib import sha256
    from json import dumps

    from anthill.contracts.evidence_access import EvidenceSpan

    record, open_access, store, case = archive
    data = b"router bgp 65000\n"
    obs = record("obs:conflict", data)
    digest = sha256(data).hexdigest()
    legacy_id = "span:" + sha256(dumps([
        case.case_id, obs.observation_id, "stdout", 0, len(data), digest,
    ]).encode()).hexdigest()
    legacy = EvidenceSpan(span_id=legacy_id, observation_id=obs.observation_id,
        stream="stdout", start_byte=0, end_byte=len(data), blob_digest="0" * 64,
        slice_digest=digest, retained_by="old", receipt_id="old")
    with store.transaction() as tx:
        tx.retain_span(case.case_id, legacy)
    session = open_access()
    session.epochs = ContextEpochs(config_epoch="old")
    feedback = read(session, obs.observation_id, 0, len(data))
    session.delivered(feedback, "test")
    with pytest.raises(ContractViolation, match="EVIDENCE_LEGACY_SPAN_CONFLICT"):
        cite(session, feedback["windows"][0]["receipt_id"])


def test_large_structure_selection_is_contiguous_and_delivered(archive):
    record, open_access, store, case = archive
    prefix = b"hostname CE\n!\n"
    block = b"router bgp 65000\n" + b" neighbor 192.0.2.1 description \xe6\x8e\xa5\xe5\x8f\xa3\n" * 1200
    suffix = b"!\ninterface eth0\n description other\n!\n"
    data = prefix + block + suffix
    record("obs:large", data)
    session = open_access()
    session.epochs = ContextEpochs(config_epoch="old")
    query = dict(operation="select_structure", observation_ids=["obs:large"], stream="stdout",
                 kind="config_block", anchor_byte=len(prefix) + 30)
    pages = []
    cursor = None
    while True:
        response = perform(session, **query, cursor=cursor)
        assert response["status"] == "OK"
        assert response["structure_range"] == [len(prefix), len(prefix) + len(block)]
        window = response["windows"][0]
        assert window["text"].encode() == data[window["start_byte"]:window["end_byte"]]
        session.delivered(response, "test")
        pages.append(window)
        cursor = response["next_cursor"]
        if cursor is None:
            break
    assert b"".join(page["text"].encode() for page in pages) == block
    assert all(a["end_byte"] == b["start_byte"] for a, b in zip(pages, pages[1:]))
    receipt = pages[0]["receipt_id"]
    with pytest.raises(ContractViolation, match="EVIDENCE_WINDOW_TOO_WIDE"):
        cite(session, receipt, (pages[0]["start_byte"], pages[1]["end_byte"]))
    span = cite(session, receipt, (len(prefix), len(prefix) + 16))
    other = open_access(actor="verifier")
    other.store = SQLiteDomainStore(store.path)
    selected = perform(other, operation="inspect", ref=span.span_id)
    assert selected["windows"][0]["text"].encode() == data[len(prefix):len(prefix) + 16]
    assert store.path.exists() and case.case_id


def test_json_structure_uses_exact_byte_offsets_and_rejects_invalid(archive):
    record, open_access, _, _ = archive
    data = ('{"outer": [{"name": "接口", "value": "}\\\"{"}, {"n": 2}]}').encode()
    record("obs:json", data)
    session = open_access()
    anchor = data.index("接口".encode())
    response = perform(session, operation="select_structure", observation_ids=["obs:json"],
                       stream="stdout", kind="json_object", anchor_byte=anchor)
    start, end = response["structure_range"]
    assert data[start:end].startswith(b'{"name"')
    assert response["windows"][0]["text"].encode() == data[start:end]
    record("obs:bad", b'{"name": 1')
    rejected = perform(session, operation="select_structure", observation_ids=["obs:bad"],
                       stream="stdout", kind="json_object", anchor_byte=2)
    assert rejected["code"] == "RAW_OUTPUT_JSON_INVALID"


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
    selected = perform(other, operation="inspect", ref=retained.span_id)
    assert selected["windows"][0]["text"] == "ine on"
    (blob,) = Path(store.path.parent).rglob(retained.blob_digest)
    blob.write_bytes(b"x" * observation.raw_output_refs[0].captured_bytes)
    rejected = perform(other, operation="inspect", ref=retained.span_id)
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
                "operation": "read", "observation_ids": ["obs:1"], "stream": "stdout",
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

    first_sent = session.select_working_set([dict(first)])
    session.dispatch_working_set("llm:failed", first_sent)
    redelivery = session.prepare_delivery(feedback, "llm:success")
    second_sent = session.select_working_set([dict(redelivery)])
    session.dispatch_working_set("llm:success", second_sent)
    assert session.budget.used[BudgetResource.MODEL_RAW_BYTES] == 2 * len(b"valid historical bytes")
    assert redelivery["windows"] == first["windows"]
    assert session.budget.used[BudgetResource.EVIDENCE_ACCESS] == used
    session.confirm_working_set("llm:success", second_sent)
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
    events = [event["payload"] for event in session.trace.events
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
            "operation": "read", "observation_ids": [observation.observation_id],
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
    [window] = first.select_working_set([])
    assert first.confirmed_stdout_receipt(window["receipt_id"]) is not None
    assert not second.select_working_set([])
    assert not second.delivered_answer_receipts(window["receipt_id"])
    assert second.confirmed_stdout_receipt(window["receipt_id"]) is None
    other = read(second, row.observation_id, 0, 24)
    send(second, "second", other)
    [own_window] = second.select_working_set([])
    assert own_window["slice_digest"] == window["slice_digest"]
    assert own_window["receipt_id"] != window["receipt_id"]

    another_case = case.model_copy(update={"case_id": "case:another"})
    with store.transaction() as tx:
        tx.create(another_case)
    first.case = lambda: another_case
    assert first.select_working_set([]) == []
    assert not first.delivered_answer_receipts(window["receipt_id"])
    assert first.confirmed_stdout_receipt(window["receipt_id"]) is None


def test_working_set_preserves_each_authorized_stream_without_granting_answer_basis(archive):
    record, open_access, _, _ = archive
    row = record("obs:streams", b"route selected", stderr=b"operator notice")
    access = open_access()
    access.epochs = ContextEpochs(config_epoch="old")
    for stream in ("stdout", "stderr"):
        feedback = perform(access, operation="read", observation_ids=[row.observation_id],
                           stream=stream, byte_range=(0, 12))
        send(access, stream, feedback)
    windows = access.select_working_set([])
    assert [window["stream"] for window in windows] == ["stdout", "stderr"]
    assert access.delivered_answer_receipts(row.observation_id) == (f"receipt:{windows[0]['receipt_id']}",)


def test_visibility_partitions_capacity_closure_and_subrange(archive):
    record, open_access, _, _ = archive
    source = record("obs:visible", b"x" * 4785)
    session = open_access()
    session.epochs = ContextEpochs(config_epoch="old")
    first = send(session, "first", read(session, source.observation_id, 0, 2048))
    send(session, "second", read(session, source.observation_id, 2048, 4096))
    assert read(session, source.observation_id, 2048, 4096)["status"] == "ALREADY_IN_CONTEXT"
    session.raw_turn_bytes = 2048
    feedback = read(session, source.observation_id, 2048, 4096)
    windows = session.select_working_set([feedback])
    assert feedback["archive_visibility"] == {
        "captured_bytes": 4785, "max_window_bytes": 4096, "in_context": [[2048, 4096]],
        "evicted": [[0, 2048]], "unread": [[4096, 4785]],
    }
    session.dispatch_working_set("smaller", windows)
    session.confirm_working_set("smaller", windows)
    receipt = first[0]["receipt_id"]
    assert cite(session, receipt, (640, 980)).end_byte == 980
    assert cite(session, receipt, (2000, 2050)).end_byte == 2050
    with pytest.raises(ContractViolation, match="EVIDENCE_WINDOW_NOT_DELIVERED"):
        cite(session, windows[0]["receipt_id"], (4000, 4200))
    recalled = read(session, source.observation_id, 0, 2048)
    assert recalled["status"] == "OK"
    tail = read(session, source.observation_id, 4096, 4785)
    sent = send(session, "terminal", recalled, tail, terminal=True)
    assert [(row["start_byte"], row["end_byte"]) for row in sent] == [(4096, 4785)]
    session.permits_observation = lambda _: False
    assert read(session, source.observation_id, 0, 2048)["code"] == "OBSERVATION_OUTSIDE_ASSIGNMENT"


@pytest.mark.parametrize("capacity", [12, 25])
def test_joint_acquisition_prefers_new_source_before_archive_recall(archive, capacity):
    record, open_access, _, _ = archive
    for source, body in (("old", b"older"), ("fresh", b"fresh material"), ("recall", b"recall")):
        record("obs:" + source, body)
    access = open_access()
    access.epochs = ContextEpochs(config_epoch="old")
    send(access, "prior", read(access, "obs:old", 0, 5))
    fresh = read(access, "obs:fresh", 0, 14) | {"_projection_source": "TOOL_RESULT"}
    recall = read(access, "obs:recall", 0, 6)
    access.raw_turn_bytes = capacity
    windows = access.select_working_set([recall, fresh])
    if capacity == 12:
        assert [(row["observation_id"], row["end_byte"]) for row in windows] == [("obs:fresh", 12)]
        assert recall["undelivered_ranges"] == [[0, 6]]
        assert fresh["undelivered_ranges"] == [[12, 14]]
        assert fresh["code"] == recall["code"] == "WORKING_SET_CAPACITY"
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
        assert access.permits_topology_span(span.span_id)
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
    assert not access.permits_topology_span(span.span_id)
    assert access.topology_raw_observation(span.span_id) is None


def test_quote_requires_unique_confirmed_bytes_and_charges_scans(archive):
    from anthill.contracts.evidence_access import EvidenceQuote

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
    from anthill.contracts.evidence_access import EvidenceQuote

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
    first = perform(access, operation="read", observation_ids=[oid])
    assert first["windows"][0]["end_byte"] == 4096
    assert read(access, oid, 0, 4097)["code"] == "RAW_OUTPUT_INVALID_RANGE"
    other = record("obs:streams", b"output", stderr=b"error").observation_id
    assert (
        perform(access, operation="read", observation_ids=[other])["code"]
        == "EVIDENCE_STREAM_AMBIGUOUS"
    )
    assert (
        perform(access, operation="read", observation_ids=[other], stream="stderr")["windows"][0][
            "text"
        ]
        == "error"
    )


def test_wire_seen_is_independent_by_capture_stream_actor_and_completeness(archive):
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
        return {row["stream"]: row for row in
                payload["context_pack"]["observation_summary"][0]["raw_output_refs"]}

    send(sender, "gda:stdout", read(sender, source.observation_id, 0, len(data)))
    pending = perform(sender, operation="read", observation_ids=[source.observation_id],
                      stream="stderr", byte_range=(0, len(data)))["windows"]
    streams = wire(sender, source, pending)
    assert (streams["stdout"]["seen"], streams["stdout"]["visibility"]) == ("FULL", "FOLDED")
    assert (streams["stderr"]["seen"], streams["stderr"]["visibility"]) == ("UNSEEN", "PRESENT")
    assert streams["stderr"]["present_ranges"] == [[0, len(data)]]
    assert all(row["seen"] == "UNSEEN" for row in wire(verifier, source).values())
    assert wire(sender, truncated)["stdout"]["seen"] == "UNSEEN"
    send(sender, "gda:truncated", read(sender, truncated.observation_id, 0, len(data)))
    assert wire(sender, truncated)["stdout"]["seen"] == "PARTIAL"
