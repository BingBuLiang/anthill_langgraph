from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from sqlite3 import IntegrityError

import pytest
from pydantic import ValidationError

from anthill.case import evidence_access
from anthill.case.budget import BudgetLedger
from anthill.case.diagnosis_trace import DiagnosisTrace
from anthill.case.evidence_access import ACCESS_LIMITS, EvidenceAccess
from anthill.case.references import ReferenceIssue
from anthill.case.sqlite_store import DomainTransaction, SQLiteDomainStore
from anthill.contracts.case import CaseRecord, DiagnosisGoal, TaskContract
from anthill.contracts.context_pack import ContextEpochs
from anthill.contracts.enums import BudgetResource, ObservationStatus
from anthill.contracts.errors import PermissionDenied
from anthill.contracts.evidence_access import EvidenceAction
from anthill.contracts.network import ReadRequest
from anthill.contracts.observations import ObservationRecord, RawOutputRef


@pytest.fixture
def archive(tmp_path):
    case = CaseRecord(case_id="case:access", task=TaskContract(
        question="Where is the route?", goal=DiagnosisGoal.single_symptom("route missing"),
        readable_devices={"CE", "CE2", "CE3", "CE4"}, allowed_operations={"READ_DEVICE_CONFIG"},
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


def test_working_set_uses_task_priority_and_keeps_distinct_sources(archive):
    record, open_access, _, _ = archive
    session = open_access()
    session.epochs = ContextEpochs(config_epoch="old")
    session.carry_delivered_windows = True
    for index, device in enumerate(("CE", "CE2", "CE3", "CE4", "CE2")):
        text = f"substantive evidence {index}".encode()
        oid = f"obs:{index}"
        record(oid, text, device=device)
        feedback = read(session, oid, 0, len(text))
        session.dispatch_working_set(f"diag:{index}", feedback, [])
        session.delivered(feedback, f"diag:{index}")

    carried = session.carried_windows(None, priority={"obs:0", "obs:1"}, capacity=44)
    assert [window["observation_id"] for window in carried] == ["obs:1", "obs:0"]
    assert len(session.carried_windows(None)) == 5
    raw = BudgetResource.MODEL_RAW_BYTES
    scans = BudgetResource.ARCHIVE_SCAN_BYTES
    access = BudgetResource.EVIDENCE_ACCESS
    before = dict(session.budget.used)
    session.dispatch_working_set("comparison", None, carried)
    session.confirm_carried_windows("comparison", carried)
    assert session.budget.used[raw] - before[raw] == 44
    assert session.budget.used[scans] == before[scans]
    assert session.budget.used[access] == before[access]

    session.permits_raw = lambda row, stream: row.observation_id != "obs:4"
    assert len(session.carried_windows(None)) == 4
    session.epochs = ContextEpochs(config_epoch="new")
    assert session.carried_windows(None) == []


@pytest.mark.parametrize("capacity, count", [(8192, 2), (16384, 4), (32768, 6)])
def test_working_set_byte_capacity_and_utf8(archive, monkeypatch, capacity, count):
    record, open_access, _, _ = archive
    monkeypatch.setattr(evidence_access, "MODEL_RAW_TURN_BYTES", capacity)
    session = open_access()
    session.epochs = ContextEpochs(config_epoch="old")
    session.carry_delivered_windows = True
    for index in range(6):
        data = (f"{index}é" + "a").encode() * 1024
        oid = f"obs:{index}"
        record(oid, data)
        feedback = read(session, oid, 0, len(data))
        session.delivered(feedback, f"diag:{index}")
    windows = session.carried_windows(None)
    assert [row["observation_id"] for row in windows] == [
        f"obs:{index}" for index in range(5, 5 - count, -1)
    ]
    assert sum(len(row["text"].encode()) for row in windows) == 4096 * count
    quota = BudgetResource.MODEL_RAW_BYTES
    session.budget.limits[quota] = count * 4096
    session.dispatch_working_set("dispatch", None, windows)
    assert session.carried_windows(None) == []
    assert session.budget.used[quota] == count * 4096


@pytest.mark.parametrize("length", [2048, 2049, 2832, 4096])
def test_working_set_has_no_per_window_carry_threshold(archive, length):
    record, open_access, _, _ = archive
    data = b"x" * length
    row = record("obs:sized", data)
    session = open_access()
    session.epochs = ContextEpochs(config_epoch="old")
    session.carry_delivered_windows = True
    feedback = read(session, row.observation_id, 0, length)
    session.delivered(feedback, "first")
    [window] = session.carried_windows(None)
    assert (window["start_byte"], window["end_byte"]) == (0, length)
    assert window["slice_digest"] == sha256(data).hexdigest()


def test_working_set_exact_duplicates_and_union_coverage(archive, monkeypatch):
    record, open_access, _, _ = archive
    record("obs:ranges", b"abcdefghijklmnopqrstuv")
    session = open_access()
    session.epochs = ContextEpochs(config_epoch="old")
    session.carry_delivered_windows = True
    monkeypatch.setattr(evidence_access, "WORKING_SET_LOCATORS", 3)
    for index, (start, end) in enumerate(((0, 4), (8, 12), (0, 4), (3, 9), (2, 10))):
        feedback = read(session, "obs:ranges", start, end)
        if index == 2:
            assert (0, 4) not in {
                (row["start_byte"], row["end_byte"]) for row in session.carried_windows(feedback)
            }
            assert [(row["start_byte"], row["end_byte"])
                    for row in session.carried_windows(feedback)] == [(8, 12)]
        session.delivered(feedback, f"diag:{index}")
    deliveries = [row["payload"] for row in session.trace.events
                  if row["kind"] == "evidence_window_delivered"]
    assert [row["new_coverage_bytes"] for row in deliveries] == [4, 4, 0, 4, 0]
    assert len(session._recent_windows) == 3
    assert len(session.receipts) == 5
    assert all(sha256(row["text"].encode()).hexdigest() == row["slice_digest"]
               for row in session.carried_windows(None))


def test_working_set_rechecks_permission_archive_and_budgets(archive, monkeypatch):
    from anthill.contracts.errors import ContractViolation

    record, open_access, store, _ = archive
    text = b"substantive route evidence"
    record("obs:valid", text)
    record("obs:revoked", text + b"!")
    session = open_access()
    session.epochs = ContextEpochs(config_epoch="old")
    session.carry_delivered_windows = True
    for oid in ("obs:valid", "obs:revoked"):
        feedback = read(session, oid, 0, len(text))
        prepared = session.prepare_delivery(feedback, oid)
        session.delivered(prepared, oid)
    before = session.budget.used[BudgetResource.ARCHIVE_SCAN_BYTES]
    windows = session.carried_windows(None)
    assert len(windows) == 2
    after = session.budget.used[BudgetResource.ARCHIVE_SCAN_BYTES]
    assert after - before == 2 * len(text) + 1

    session.permits_raw = lambda row, _: row.observation_id == "obs:valid"
    assert [row["observation_id"] for row in session.carried_windows(None)] == ["obs:valid"]
    assert not session.delivered_answer_receipts("obs:revoked")
    session.permits_raw = None
    raw = BudgetResource.MODEL_RAW_BYTES
    prepared = session.carried_windows(None)
    session.permits_raw = lambda row, _: row.observation_id == "obs:valid"
    with pytest.raises(PermissionDenied, match="RAW_CAPTURE_OUTSIDE_ASSIGNMENT"):
        session.dispatch_working_set("revoked-after-preparation", None, prepared)
    assert session.budget.used.get(raw, 0) == 0
    session.permits_raw = None
    session.budget.limits[raw] = 0
    assert session.carried_windows(None) == []
    session.budget.limits[raw] = ACCESS_LIMITS[raw]
    scan = BudgetResource.ARCHIVE_SCAN_BYTES
    session.budget.limits[scan] = session.budget.used[scan]
    assert session.carried_windows(None) == []
    session.budget.limits[scan] = ACCESS_LIMITS[scan]
    read_output = store.read_raw_output

    def corrupt(case, observation_id, stream, **options):
        if observation_id == "obs:revoked":
            raise ContractViolation("RAW_OUTPUT_CORRUPT")
        return read_output(case, observation_id, stream, **options)

    monkeypatch.setattr(store, "read_raw_output", corrupt)
    assert [row["observation_id"] for row in session.carried_windows(None)] == ["obs:valid"]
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
    for state in states:
        session.deliver_detached(state, "scoping:2", sent=state[0])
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
    session.deliver_detached(checked, "scoping:2", sent=checked[0])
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
    session.deliver_detached(state, "scoping:2", sent=state[0])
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
    assert perform(second, operation="retain", receipt_id=receipt)["code"] == "EVIDENCE_RECEIPT_NOT_DELIVERED"
    first_span = perform(first, operation="retain", receipt_id=receipt, byte_range=(0, 16))["span"]
    span_id = first_span["span_id"]
    assert second.has_span(span_id)
    with pytest.raises(ReferenceIssue, match="EVIDENCE_SPAN_NOT_DELIVERED"):
        second.resolve_span(span_id, "span_refs", delivered=True)
    second.permits_observation = lambda _: False
    with pytest.raises(ReferenceIssue, match="EVIDENCE_SPAN_OUTSIDE_SCOPE"):
        second.resolve_span(span_id, "span_refs", delivered=True)
    second.permits_observation = None
    second_receipt = delivered_window(second, "obs:one")
    same = perform(second, operation="retain", receipt_id=second_receipt, byte_range=(0, 16))
    assert same["span"]["span_id"] == first_span["span_id"] and not same["created"]
    overlapping = perform(second, operation="retain", receipt_id=second_receipt, byte_range=(8, 24))["span"]
    different_receipt = delivered_window(second, "obs:two")
    different = perform(second, operation="retain", receipt_id=different_receipt, byte_range=(0, 16))["span"]
    from anthill.contracts.evidence_access import EvidenceSpan
    original, overlap, separate = (EvidenceSpan.model_validate(item) for item in (first_span, overlapping, different))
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
    feedback = read(session, obs.observation_id, start, end)
    receipt = feedback["windows"][0]["receipt_id"]
    assert perform(session, operation="retain", receipt_id=receipt)["code"] == "EVIDENCE_RECEIPT_NOT_DELIVERED"
    feedback = read(session, obs.observation_id, start, end)
    session.delivered(feedback, "test")
    receipt = feedback["windows"][0]["receipt_id"]
    result = perform(session, operation="retain", receipt_id=receipt)
    assert result["span"]["span_id"] == legacy_id and result["created"] is False
    with store.transaction(write=False) as tx:
        assert len(tx.spans(case.case_id)) == 1
    denied = open_access(actor="denied")
    denied.permits_raw = lambda *_: False
    assert perform(denied, operation="inspect", ref=legacy_id)["status"] == "REJECTED"
    assert perform(denied, operation="retain", receipt_id=receipt)["code"] == "EVIDENCE_RECEIPT_NOT_DELIVERED"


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
    feedback = read(session, obs.observation_id, 0, len(data))
    session.delivered(feedback, "test")
    result = perform(session, operation="retain", receipt_id=feedback["windows"][0]["receipt_id"])
    assert result["code"] == "EVIDENCE_LEGACY_SPAN_CONFLICT"


def test_large_structure_selection_is_contiguous_and_delivered(archive):
    record, open_access, store, case = archive
    prefix = b"hostname CE\n!\n"
    block = b"router bgp 65000\n" + b" neighbor 192.0.2.1 description \xe6\x8e\xa5\xe5\x8f\xa3\n" * 1200
    suffix = b"!\ninterface eth0\n description other\n!\n"
    data = prefix + block + suffix
    record("obs:large", data)
    session = open_access()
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
    assert perform(session, operation="retain", receipt_id=receipt, byte_range=(
        pages[0]["start_byte"], pages[1]["end_byte"]))["code"] == "EVIDENCE_RETAIN_RANGE_NOT_DELIVERED"
    span = perform(session, operation="retain", receipt_id=receipt, byte_range=(len(prefix), len(prefix) + 16))["span"]
    other = open_access(actor="verifier")
    other.store = SQLiteDomainStore(store.path)
    selected = perform(other, operation="inspect", ref=span["span_id"])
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
    first = read(session, observation.observation_id, 0, 8)
    (window,) = first["windows"]
    def retain(receipt, **fields):
        return perform(session, operation="retain", receipt_id=receipt, **fields)

    def code(response):
        return response["code"]

    assert code(retain(window["receipt_id"])) == "EVIDENCE_RECEIPT_NOT_DELIVERED"
    delivered = read(session, observation.observation_id, 0, 8)
    (window,) = delivered["windows"]
    session.delivered(delivered, "diag:1")
    receipt = window["receipt_id"]
    later = read(session, observation.observation_id, 10, 17)
    session.delivered(later, "diag:2")
    assert code(retain(receipt, byte_range=(0, 17))) == "EVIDENCE_RETAIN_RANGE_NOT_DELIVERED"
    assert code(perform(open_access(actor="verifier"), operation="retain",
                        receipt_id=receipt)) == "EVIDENCE_RECEIPT_NOT_DELIVERED"
    invalid = read(session, observation.observation_id, 19, 20)
    assert invalid["windows"][0]["receipt_id"] is None
    original = DomainTransaction.retain_span

    def fail(tx, case_id, span):
        original(tx, case_id, span)
        raise IntegrityError("fixture rollback")

    with monkeypatch.context() as patch:
        patch.setattr(DomainTransaction, "retain_span", fail)
        assert retain(receipt)["status"] == "REJECTED"
    with store.transaction(write=False) as tx:
        assert not tx.spans(case.case_id)
    result = retain(receipt, byte_range=(1, 7))
    assert result["created"]
    retained = result["span"]
    duplicate = retain(receipt, byte_range=(1, 7))
    assert duplicate["span"] == retained and duplicate["created"] is False

    other = open_access(actor="verifier")
    selected = perform(other, operation="inspect", ref=retained["span_id"])
    assert selected["windows"][0]["text"] == "ine on"
    (blob,) = Path(store.path.parent).rglob(retained["blob_digest"])
    blob.write_bytes(b"x" * observation.raw_output_refs[0].captured_bytes)
    rejected = perform(other, operation="inspect", ref=retained["span_id"])
    assert rejected["code"] == "RAW_OUTPUT_DIGEST_MISMATCH"
    assert retain(receipt)["code"] == "RAW_OUTPUT_DIGEST_MISMATCH"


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

    session.dispatch_working_set("llm:failed", first, [])
    redelivery = session.prepare_delivery(feedback, "llm:success")
    session.dispatch_working_set("llm:success", redelivery, [])
    assert session.budget.used[BudgetResource.MODEL_RAW_BYTES] == 2 * len(b"valid historical bytes")
    assert redelivery["windows"] == first["windows"]
    assert session.budget.used[BudgetResource.EVIDENCE_ACCESS] == used
    session.delivered(redelivery, "llm:success")
    session.delivered(redelivery, "llm:success")
    session.budget.limits[BudgetResource.EVIDENCE_ACCESS] = ACCESS_LIMITS[
        BudgetResource.EVIDENCE_ACCESS
    ]
    retained = perform(session, operation="retain", receipt_id=receipt)
    span = retained["span"]["span_id"]
    assert not session.delivered_span(span)

    other_input = read(other, source.observation_id, 0, 22)
    other_receipt = other_input["windows"][0]["receipt_id"]
    other.delivered(other_input, "llm:other")
    assert perform(other, operation="retain", receipt_id=receipt)["code"] == (
        "EVIDENCE_RECEIPT_NOT_DELIVERED"
    )
    read(session, source.observation_id, 0, 5)
    session.discard_feedback()
    assert not session._pending and receipt in session.receipts and other_receipt in other.receipts
    events = [event["payload"] for event in session.trace.events
              if event["kind"] == "evidence_window_delivered"]
    assert [row["invocation"] for row in events] == ["llm:success", "llm:other"]
    with store.transaction(write=False) as tx:
        assert tx.span(case.case_id, span) is not None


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
        access.carry_delivered_windows = True
    feedback = read(first, row.observation_id, 0, 24)
    first.dispatch_working_set("first", feedback, [])
    first.delivered(feedback, "first")
    [window] = first.carried_windows(None)
    assert first.confirmed_stdout_receipt(window["receipt_id"]) is not None
    assert not second.carried_windows(None)
    assert not second.delivered_answer_receipts(window["receipt_id"])
    assert second.confirmed_stdout_receipt(window["receipt_id"]) is None
    other = read(second, row.observation_id, 0, 24)
    second.dispatch_working_set("second", other, [])
    second.delivered(other, "second")
    [own_window] = second.carried_windows(None)
    assert own_window["slice_digest"] == window["slice_digest"]
    assert own_window["receipt_id"] != window["receipt_id"]

    another_case = case.model_copy(update={"case_id": "case:another"})
    with store.transaction() as tx:
        tx.create(another_case)
    first.case = lambda: another_case
    assert first.carried_windows(None) == []
    assert not first.delivered_answer_receipts(window["receipt_id"])
    assert first.confirmed_stdout_receipt(window["receipt_id"]) is None


def test_working_set_preserves_each_authorized_stream_without_granting_answer_basis(archive):
    record, open_access, _, _ = archive
    row = record("obs:streams", b"route selected", stderr=b"operator notice")
    access = open_access()
    access.epochs = ContextEpochs(config_epoch="old")
    access.carry_delivered_windows = True
    for stream in ("stdout", "stderr"):
        feedback = perform(access, operation="read", observation_ids=[row.observation_id],
                           stream=stream, byte_range=(0, 12))
        access.dispatch_working_set(stream, feedback, [])
        access.delivered(feedback, stream)
    windows = access.carried_windows(None)
    assert [window["stream"] for window in windows] == ["stderr", "stdout"]
    assert access.delivered_answer_receipts(row.observation_id) == (f"receipt:{windows[1]['receipt_id']}",)


@pytest.mark.parametrize("reserve", [0, 4096])
async def test_sdk_fixed_size_projection_comparison(archive, monkeypatch, tmp_path, reserve):
    import json

    import httpx
    import openai

    from anthill.diagnosis.agents.structured import ModelDelivery, invoke_with_delivery
    from anthill.diagnosis.general_diagnosis.native_tools import diagnosis_native_tools
    from anthill.infrastructure.agent_backends.structured_openai import OpenAIStructuredModel

    record, open_access, _, case = archive
    observations = [
        record(f"obs:handoff:{i}", bytes([65 + i]) * length, device=device)
        for i, (length, device) in enumerate(zip(
            (2000, 2200, 2500, 2847), ("CE", "CE2", "CE3", "CE4"), strict=True,
        ))
    ]
    new = record("obs:later", b"F" * 4785)
    access = open_access()
    access.epochs = ContextEpochs(config_epoch="old")
    access.carry_delivered_windows = True
    access.budget.limits[BudgetResource.MODEL_RAW_BYTES] = 109_500
    requests = []
    client = openai.AsyncOpenAI

    def provider(request):
        body = json.loads(request.content)
        wire = json.loads(body["messages"][-1]["content"])
        requests.append(wire)
        return httpx.Response(200, json={
            "id": "fixture", "object": "chat.completion", "created": 1, "model": "fixture",
            "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
                "role": "assistant", "tool_calls": [{"id": "fixture", "type": "function",
                    "function": {"name": "inspect_evidence", "arguments": "{}"}}],
            }}],
        })

    monkeypatch.setattr(openai, "AsyncOpenAI", lambda **kwargs: client(
        **kwargs, http_client=httpx.AsyncClient(transport=httpx.MockTransport(provider)),
    ))
    sdk = OpenAIStructuredModel(
        DiagnosisTrace(case.case_id, None), api_key="fixture", model="fixture",
        base_url="https://fixture.invalid/v1",
    )
    handoffs = [access.prepare_handoff(row.observation_id, row.raw_output_refs[0].captured_bytes)
                for row in observations]
    handoff_windows = [w | {"projection_source": "HANDOFF"}
                       for state in handoffs for w in state[0]["windows"]]
    for index in range(13):
        explicit = (
            read(access, new.observation_id, 0, 4096) if index == 11 else
            read(access, new.observation_id, 4096, 4785) if index == 12 else None
        )
        if explicit is not None:
            explicit = access.bound_feedback(
                access.prepare_delivery(explicit, f"fixture:{index}"), set(),
                access.raw_turn_capacity(),
            )
        windows = handoff_windows if index == 0 else access.carried_windows(
            explicit, reserve=reserve, carry_rounds=2 if reserve else None,
        )
        payload = {"previously_delivered_windows": windows, "evidence_access_feedback": explicit}

        def confirm(current, _, invocation, first=index == 0):
            sent = current["previously_delivered_windows"]
            feedback = current["evidence_access_feedback"]
            if first:
                for state in handoffs:
                    access.deliver_detached(state, invocation, sent={"windows": sent})
            access.delivered(feedback, invocation)
            access.confirm_request([*sent, *(feedback or {}).get("windows", [])])

        def dispatch(current, _, invocation):
            access.dispatch_working_set(
                invocation, current["evidence_access_feedback"], current["previously_delivered_windows"],
            )

        messages = [{"role": "user", "content": json.dumps(payload)}]
        await invoke_with_delivery(
            sdk.propose_tools("diagnosis.general", "", messages, diagnosis_native_tools({})),
            ModelDelivery("diagnosis.general", f"fixture:{index}", confirm, on_dispatch=dispatch),
            messages, managed=True,
        )
    replayed = [sum(len(window["text"].encode()) for window in row["previously_delivered_windows"])
                for row in requests]
    assert replayed[:3] == [9547] * 3
    if reserve:
        assert replayed[3:12] == [0] * 9
        assert replayed[12] == 4096
    else:
        assert replayed[:11] == [9547] * 11
    for wire, length in zip(requests[-2:], (4096, 689 if reserve else 387), strict=True):
        [window] = wire["evidence_access_feedback"]["windows"]
        assert window["end_byte"] - window["start_byte"] == length
    dispatches = [row["payload"] for row in access.trace.events
                  if row["kind"] == "evidence_working_set_dispatched"]
    assert sum(row["charged_bytes"] for row in dispatches) == access.budget.used[BudgetResource.MODEL_RAW_BYTES]
    (tmp_path / "p1c-dispatch.json").write_text(json.dumps(dispatches))


def test_visible_range_uses_trusted_request_and_allows_force_and_expired_reads(archive):
    record, open_access, _, _ = archive
    source = record("obs:visible", b"abcdefghij")
    session = open_access()
    session.epochs = ContextEpochs(config_epoch="old")
    session.carry_delivered_windows = True
    feedback = read(session, source.observation_id, 0, 6)
    assert session.delivered(feedback, "first")
    assert read(session, source.observation_id, 0, 6)["status"] == "OK"
    session.confirm_request(feedback["windows"])
    assert read(session, source.observation_id, 0, 6)["status"] == "ALREADY_IN_CONTEXT"
    partial = read(session, source.observation_id, 4, 10)
    assert partial["visible_ranges"] == [[4, 6]]
    assert partial["missing_ranges"] == [[6, 10]]
    forced = perform(session, operation="read", observation_ids=[source.observation_id],
                     stream="stdout", byte_range=(0, 6), force_reproject=True)
    assert forced["status"] == "OK" and forced["windows"][0]["text"] == "abcdef"
    session.confirm_request([])
    assert read(session, source.observation_id, 0, 6)["status"] == "OK"
    session.confirm_request(feedback["windows"])
    session.permits_observation = lambda _: False
    assert read(session, source.observation_id, 0, 6)["code"] == "OBSERVATION_OUTSIDE_ASSIGNMENT"
