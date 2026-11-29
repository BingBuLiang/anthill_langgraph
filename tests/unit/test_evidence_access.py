from datetime import UTC, datetime
from pathlib import Path
from sqlite3 import IntegrityError

import pytest
from pydantic import ValidationError

from anthill.case.budget import BudgetLedger
from anthill.case.diagnosis_trace import DiagnosisTrace
from anthill.case.evidence_access import ACCESS_LIMITS, EvidenceAccess
from anthill.case.sqlite_store import DomainTransaction, SQLiteDomainStore
from anthill.contracts.case import CaseRecord, DiagnosisGoal, TaskContract
from anthill.contracts.context_pack import ContextEpochs, EvidenceSummary
from anthill.contracts.enums import BudgetResource, ObservationStatus
from anthill.contracts.evidence_access import EvidenceAction
from anthill.contracts.network import ReadRequest
from anthill.contracts.observations import ObservationRecord, RawOutputRef


@pytest.fixture
def archive(tmp_path):
    case = CaseRecord(case_id="case:access", task=TaskContract(
        question="Where is the route?", goal=DiagnosisGoal.single_symptom("route missing"),
        readable_devices={"CE"}, allowed_operations={"READ_DEVICE_CONFIG"},
    ))
    store = SQLiteDomainStore(tmp_path / "access.sqlite")
    with store.transaction() as tx:
        tx.create(case)

    def record(oid: str, data: bytes, *, truncated: bool = False):
        digest = store.raw_outputs(case.case_id).put(data)
        request = ReadRequest(
            case_id=case.case_id, request_id=oid, device="CE", operation="READ_DEVICE_CONFIG",
            args={"section": "bgp"},
        )
        observation = ObservationRecord(
            case_id=case.case_id, observation_id=oid, request_id=oid, device="CE",
            operation=request.operation, request=request, collected_at=datetime.now(UTC),
            status=ObservationStatus.SUCCEEDED, raw_archive_status="AVAILABLE",
            payload={"config_epoch": "old"}, truncated=truncated, raw_output_refs=(
                RawOutputRef(stream="stdout", digest=digest, captured_bytes=len(data),
                             truncated=truncated, capture_complete=not truncated),
            ),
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


def test_inline_stdout_requires_complete_authorized_archive_and_budget(archive):
    record, open_access, _, _ = archive
    text = "BGP peer 状态\n" * 600
    record("obs:short", text.encode())
    record("obs:truncated", b"incomplete", truncated=True)
    record("obs:below-boundary", b"x" * (16 * 1024 - 1))
    record("obs:boundary", b"x" * (16 * 1024))
    record("obs:large", b"x" * (16 * 1024 + 1))
    session = open_access()
    assert session.inline_stdout("obs:short") == text
    for _ in range(20):
        assert session.inline_stdout("obs:short") == text
    assert session.budget.used.get(BudgetResource.MODEL_RAW_BYTES, 0) == 0
    assert session.budget.used[BudgetResource.ARCHIVE_SCAN_BYTES] == 21 * len(text.encode())
    assert session.inline_stdout("obs:truncated") is None
    assert session.inline_stdout("obs:below-boundary") == "x" * (16 * 1024 - 1)
    assert session.inline_stdout("obs:boundary") is None
    assert session.inline_stdout("obs:large") is None
    assert open_access(False).inline_stdout("obs:short") is None
    session.permits_raw = lambda _: False
    assert session.inline_stdout("obs:short") is None
    limits = dict(ACCESS_LIMITS)
    limits[BudgetResource.ARCHIVE_SCAN_BYTES] = 1
    assert open_access(limits=limits).inline_stdout("obs:short") is None


def test_inline_projection_limits_bytes_and_prefers_recent_observations(archive):
    record, open_access, _, _ = archive
    observations = [record(f"obs:{index}", ("界" * 4000).encode()) for index in range(4)]
    summaries = tuple(EvidenceSummary.model_construct(
        evidence_id=f"ev:{index}", observation_id=row.observation_id,
        fact={"kind": "raw_cli"}, active=True,
    ) for index, row in enumerate(observations))
    session = open_access()
    result = session.project_inline_evidence(summaries, observations)
    assert [row.evidence_id for row in result] == [f"ev:{i}" for i in range(4)]
    assert all("raw_text" not in row.fact for row in result[:2])
    assert all("INSPECT_EVIDENCE" in row.fact["retrieval_guidance"] for row in result[:2])
    assert all(row.fact["raw_text"] == "界" * 4000 for row in result[2:])
    assert sum(len(row.fact.get("raw_text", "").encode()) for row in result) == 24000
    assert session.budget.used[BudgetResource.ARCHIVE_SCAN_BYTES] == 24000
    assert session.project_inline_evidence(summaries, observations) == result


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
    selected = perform(other, operation="selected", span_id=retained["span_id"])
    assert selected["windows"][0]["text"] == "ine on"
    (blob,) = Path(store.path.parent).rglob(retained["blob_digest"])
    blob.write_bytes(b"x" * observation.raw_output_refs[0].captured_bytes)
    rejected = perform(other, operation="selected", span_id=retained["span_id"])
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
    first = session.prepare_delivery(feedback, "llm:failed", False)
    assert first["windows"][0]["epoch_match"] == "HISTORICAL"
    receipt = first["windows"][0]["receipt_id"]
    assert receipt not in session.receipts
    used = session.budget.used[BudgetResource.EVIDENCE_ACCESS]
    session.budget.limits[BudgetResource.EVIDENCE_ACCESS] = used

    redelivery = session.prepare_delivery(feedback, "llm:success", True)
    session.dispatch_redelivery("llm:success")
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
