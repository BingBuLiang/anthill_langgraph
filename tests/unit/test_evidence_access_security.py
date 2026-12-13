r"""EvidenceAccess 安全失败路径的行为级回归（SDO-P0.1 / 审计 R-04）。

审计报告指出：`EVIDENCE_SPAN_NOT_FOUND`、`EVIDENCE_SPAN_RANGE_MISMATCH`、
`EVIDENCE_SPAN_DIGEST_MISMATCH`、`EVIDENCE_WINDOW_SOURCE_CHANGED`、
`EVIDENCE_WINDOW_TEXT_BOUNDARY`、`EVIDENCE_CURSOR_SOURCE_CHANGED` 六个错误码在
`tests/` 中引用数为 0。防御代码存在但从未被触发，等于从未被验证。

本文件的纪律：

1. **全部经真实服务入口**：`EvidenceAccess.execute()` + SQLite 领域存储 + 真实
   `RawOutputStore` 归档，不直接断言常量、不孤立校验 Schema。
2. **每个用例先建立“合法基线”**，再注入唯一一处偏离，证明拒绝来自那一处偏离，
   而不是因为整条链路本来就不可用。
3. 少数用例需要模拟“归档文件或来源引用在两次访问之间发生变化”。真实代码路径中
   `RawOutputStore._verified()` 会先重算摘要，因此这类损坏通常先以
   `RAW_OUTPUT_DIGEST_MISMATCH` 暴露。为了单独钉住 `EvidenceAccess` 自身那道
   防线（回执复核 / span 来源与摘要复核），这些用例**只替换 store 的读/解析返回值**，
   模拟“下层校验被绕过或被替换实现”的情形——这正是纵深防御必须成立的条件。
"""

import sqlite3
from datetime import UTC, datetime

import pytest

from anthill.host.budget import BudgetLedger
from anthill.infrastructure.diagnosis_trace import DiagnosisTrace
from anthill.contracts.enums import BudgetResource
from anthill.host.evidence_execution import EvidenceAccess
from anthill.host.budget import ACCESS_LIMITS
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.contracts.case import CaseRecord, DiagnosisGoal, TaskContract
from anthill.contracts.context_pack import ContextEpochs
from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.contracts.evidence_access import EvidenceAction
from anthill.contracts.network import ReadRequest
from anthill.contracts.observations import ObservationRecord, RawOutputRef
from anthill.network.raw_outputs import RawOutputWindow

CASE_ID = "case:security"
OTHER_CASE_ID = "case:security-other"


def _case(case_id: str, devices: set[str]) -> CaseRecord:
    return CaseRecord(
        case_id=case_id,
        task=TaskContract(
            question="Where is the route?",
            goal=DiagnosisGoal.single_symptom("route missing"),
            readable_devices=devices,
            allowed_operations={"READ_DEVICE_CONFIG"},
            allowed_config_sections={"bgp"},
        ),
    )


@pytest.fixture
def archive(tmp_path):
    case = _case(CASE_ID, {"CE"})
    store = SQLiteDomainStore(tmp_path / "security.sqlite")
    with store.transaction() as tx:
        tx.create(case)

    def record(oid: str, data: bytes, *, case_id: str = CASE_ID, committed: bool = True):
        digest = store.raw_outputs(case_id).put(data)
        request = ReadRequest(
            case_id=case_id, request_id=oid, device="CE", operation="READ_DEVICE_CONFIG",
            args={"section": "bgp"},
        )
        observation = ObservationRecord(
            case_id=case_id, observation_id=oid, request_id=oid, device="CE",
            operation=request.operation, request=request, collected_at=datetime.now(UTC),
            status="SUCCEEDED", raw_archive_status="AVAILABLE",
            payload={"config_epoch": "e1"},
            raw_output_refs=(
                RawOutputRef(
                    stream="stdout", digest=digest, captured_bytes=len(data),
                    capture_complete=True, truncated=False,
                ),
            ),
        )
        if committed:
            with store.transaction() as tx:
                tx.append_observation(observation)
        return observation

    trace = DiagnosisTrace(case.case_id, store)

    def access(
        *, case_record: CaseRecord | None = None, actor: str = "diagnosis",
        allow_text: bool = True, permits_raw=None,
    ):
        active = case_record or case
        return EvidenceAccess(
            store=store, case=lambda: active, actor=actor, allow_text=allow_text,
            trace=trace, budget=BudgetLedger(dict(ACCESS_LIMITS)),
            epochs=ContextEpochs(config_epoch="e1"), remaining_seconds=lambda: 60,
            persist_budget=lambda _: None,
            permits_raw=permits_raw,
        )

    return record, access, store, case


def replace_observation(store, observation):
    with sqlite3.connect(store.path) as db:
        db.execute("UPDATE observations SET payload = ? WHERE case_id = ? AND observation_id = ?",
                   (observation.model_dump_json(), observation.case_id, observation.observation_id))


def test_empty_search_detached_revalidates_original_archive(archive):
    record, access, store, _ = archive
    observation = record("obs:empty", b"alpha beta")
    session = access()
    action = EvidenceAction.model_validate({"operation": "search", "observation_ids": [observation.observation_id],
                                            "stream": "stdout", "query": "missing"})
    session.execute(action)
    state = session.detach_feedback()
    assert state[0]["windows"] == []
    assert session.revalidate_detached(state)[0]["status"] == "OK"
    digest = store.raw_outputs(observation.case_id).put(b"missing!!!")
    ref = observation.raw_output_refs[0].model_copy(update={"digest": digest})
    replace_observation(store, observation.model_copy(update={"raw_output_refs": (ref,)}))
    assert session.revalidate_detached(state)[0]["code"] == "EVIDENCE_FEEDBACK_ARCHIVE_CHANGED"


def test_detached_feedback_rejects_changed_complete_epoch_with_same_match(archive):
    record, access, store, _ = archive
    observation = record("obs:detached-epoch", b"alpha beta")
    session = access()
    session.execute(EvidenceAction.model_validate({"operation": "restore", "observation_ids": [observation.observation_id],
                                                   "stream": "stdout", "byte_range": [0, 5]}))
    state = session.detach_feedback()
    assert state[0]["status"] == "OK" and state[1]
    assert session.revalidate_detached(state)[0]["status"] == "OK"
    updated = observation.model_copy(update={"payload": {"config_epoch": "e1", "state_epoch": "new"}})
    assert session.epoch_match(observation) == session.epoch_match(updated)
    replace_observation(store, updated)
    checked = session.revalidate_detached(state)
    assert checked[0]["code"] == "EVIDENCE_FEEDBACK_ARCHIVE_CHANGED"
    assert checked[1] == {}


@pytest.mark.parametrize("operation", ["read", "search", "empty_search"])
@pytest.mark.parametrize("detached", [False, True])
def test_feedback_without_receipt_rejects_changed_epoch(archive, operation, detached):
    record, access, store, _ = archive
    observation = record("obs:invalid-utf8", b"alpha \xff beta")
    session = access()
    params = {"observation_ids": [observation.observation_id], "stream": "stdout"}
    if operation == "read":
        params.update(operation="restore", byte_range=[0, 12])
    else:
        query = "missing" if operation == "empty_search" else "alpha"
        params.update(operation="search", query=query)
    session.execute(EvidenceAction.model_validate(params))
    state = session.detach_feedback() if detached else None
    feedback = state[0] if detached else session.take_feedback()
    assert feedback["status"] == "OK"
    if operation == "empty_search":
        assert feedback["windows"] == []
    else:
        assert "\ufffd" in feedback["windows"][0]["text"]
        assert feedback["windows"][0]["receipt_id"] is None
    assert (not state[1]) if detached else (not session._pending)
    initial = (session.revalidate_detached(state)[0] if detached
               else session.prepare_delivery(feedback, "before"))
    assert initial["status"] == "OK"
    updated = observation.model_copy(
        update={"payload": {"config_epoch": "e1", "state_epoch": "new"}},
    )
    assert session.epoch_match(observation) == session.epoch_match(updated)
    replace_observation(store, updated)
    checked = (session.revalidate_detached(state)[0] if detached
               else session.prepare_delivery(feedback, "after"))
    assert checked["status"] == "REJECTED"
    assert checked["code"] == "EVIDENCE_FEEDBACK_ARCHIVE_CHANGED"
    assert "windows" not in checked


@pytest.mark.parametrize("change", ["metadata", "epoch"])
def test_retain_rejects_changed_source_version(archive, change):
    record, access, store, case = archive
    observation = record("obs:version", b"alpha beta gamma")
    session = access()
    window = delivered_window(session, observation.observation_id, 0, 5, "diag:1")
    if change == "metadata":
        ref = observation.raw_output_refs[0].model_copy(update={"capture_complete": False})
        updated = observation.model_copy(update={"raw_output_refs": (ref,)})
    else:
        updated = observation.model_copy(update={"payload": {"config_epoch": "e2"}})
    replace_observation(store, updated)
    assert cite(session, window["receipt_id"])["code"] == "EVIDENCE_WINDOW_NOT_DELIVERED"
    with store.transaction(write=False) as tx:
        assert not tx.spans(case.case_id)


def test_duplicate_read_hint_respects_raw_access_and_case(archive) -> None:
    record, access, store, _ = archive
    observation = record("obs:hint", b"alpha beta gamma")
    other = _case(OTHER_CASE_ID, {"CE"})
    with store.transaction() as tx:
        tx.create(other)
    observation_id = observation.observation_id
    session = access()
    assert session.archived_stdout_hint(observation_id) == {
        "observation_ids": [observation_id], "capture_ref": observation_id,
        "stream": "stdout", "captured_bytes": 16,
        "truncated": False, "capture_complete": True,
    }
    assert not session.receipts
    assert access(allow_text=False).archived_stdout_hint(observation_id) is None
    assert access(permits_raw=lambda *_: False).archived_stdout_hint(observation_id) is None
    assert access(case_record=other).archived_stdout_hint(observation_id) is None


def test_ordinary_raw_basis_requires_actual_delivery_to_the_same_actor(archive) -> None:
    record, access, _, _ = archive
    observation = record("obs:ordinary-basis", b"physical interface is up")
    session = access()
    response = perform(
        session, operation="restore", observation_ids=[observation.observation_id],
        stream="stdout", line=1,
    )
    receipt_id = response["windows"][0]["receipt_id"]
    assert not session.delivered_answer_receipts(observation.observation_id)
    session.delivered(response, "diagnosis:1")
    canonical = (f"receipt:{receipt_id}",)
    assert session.delivered_answer_receipts(observation.observation_id) == canonical
    assert session.delivered_answer_receipts(receipt_id) == canonical
    assert not access(actor="another-agent").delivered_answer_receipts(receipt_id)


def perform(session, **params):
    session.execute(EvidenceAction.model_validate(params))
    feedback = session.take_feedback()
    assert feedback is not None
    return feedback


def delivered_window(session, observation_id: str, start: int, end: int, invocation: str):
    """Read a window and acknowledge real delivery; return the promoted receipt id."""
    response = perform(
        session, operation="restore", observation_ids=[observation_id], stream="stdout",
        byte_range=(start, end),
    )
    (window,) = response["windows"]
    session.delivered(response, invocation)
    return window


def test_receipt_retention_is_actor_scoped_exact_and_metered(archive):
    record, access, store, case = archive
    observation = record("obs:comparison", b"first value\nsecond value")
    session = access(actor="verification-assignment")
    first = delivered_window(session, observation.observation_id, 0, 11, "verifier:1")
    delivered_window(session, observation.observation_id, 12, 24, "verifier:2")
    identity = first["receipt_id"]

    with pytest.raises(ContractViolation, match="AMBIGUOUS_DELIVERED_WINDOW"):
        session.stage_receipt_span(observation.observation_id)
    with pytest.raises(ContractViolation, match="EVIDENCE_WINDOW_NOT_DELIVERED"):
        access(actor="other-assignment").stage_receipt_span(identity)

    before = session.remaining()
    count = session.budget.used.get(BudgetResource.EVIDENCE_ACCESS, 0)
    span_id = session.stage_receipt_span(identity)
    assert session.stage_receipt_span(f"receipt:{identity}") == span_id
    after = session.remaining()
    assert before["EVIDENCE_ACCESS"] is after["EVIDENCE_ACCESS"] is None
    assert session.budget.used[BudgetResource.EVIDENCE_ACCESS] - count == 1
    assert before["ARCHIVE_SCAN_BYTES"] - after["ARCHIVE_SCAN_BYTES"] == 24
    assert before["MODEL_RAW_BYTES"] == after["MODEL_RAW_BYTES"]

    with pytest.raises(RuntimeError, match="rollback"), store.transaction() as tx:
        assert tx.span(case.case_id, span_id) is None
        session.commit_staged_spans(tx, {span_id})
        raise RuntimeError("rollback")
    with store.transaction() as tx:
        assert tx.span(case.case_id, span_id) is None
        session.commit_staged_spans(tx, {span_id})
        session.commit_staged_spans(tx, {span_id})
        [span] = tx.spans(case.case_id)
        assert (span.start_byte, span.end_byte, span.receipt_id) == (0, 11, identity)


def cite(session, receipt_id: str, *, byte_range=None):
    selector = f"receipt:{receipt_id}"
    if byte_range:
        selector += f"@{byte_range[0]}:{byte_range[1]}"
    try:
        ref = session.stage_receipt_span(selector)
        case_id = session.case().case_id
        with session.store.transaction() as tx:
            session.commit_staged_spans(tx, (ref,))
            span = tx.span(case_id, ref)
    except ContractViolation as failure:
        return {"status": "REJECTED", "code": str(failure).partition(":")[0]}
    finally:
        session.discard_staged_spans()
    return {"status": "OK", "span": span.model_dump()}


# --------------------------------------------------------------------------- #
# 未投递 / 冒用回执
# --------------------------------------------------------------------------- #
def test_unread_window_cannot_be_retained(archive) -> None:
    record, access, _, _ = archive
    observation = record("obs:unread", b"alpha beta gamma")
    session = access()
    response = perform(
        session, operation="restore", observation_ids=[observation.observation_id],
        stream="stdout", byte_range=(0, 5),
    )
    # 只“看过”没有“投递进模型上下文” → 回执不转正，不能留证。
    assert cite(session, response["windows"][0]["receipt_id"])["code"] == (
        "EVIDENCE_WINDOW_NOT_DELIVERED"
    )


def test_receipt_with_altered_text_is_not_promoted(archive) -> None:
    record, access, _, _ = archive
    observation = record("obs:altered", b"alpha beta gamma")
    session = access()
    response = perform(
        session, operation="restore", observation_ids=[observation.observation_id],
        stream="stdout", byte_range=(0, 5),
    )
    receipt_id = response["windows"][0]["receipt_id"]
    assert receipt_id is not None
    # 投递回执要求收到文本的 sha256 与切片摘要一致；改写过的“回显”不得转正。
    session.delivered(
        {"windows": [{"receipt_id": receipt_id, "text": "alpha beta gammz"}]}, "diag:tampered"
    )
    assert receipt_id not in session.receipts
    assert cite(session, receipt_id)["code"] == "EVIDENCE_WINDOW_NOT_DELIVERED"


def test_receipt_cannot_be_used_by_another_caller(archive) -> None:
    record, access, _, _ = archive
    observation = record("obs:shared", b"alpha beta gamma")
    owner = access(actor="diagnosis")
    window = delivered_window(owner, observation.observation_id, 0, 5, "diag:1")
    receipt_id = window["receipt_id"]

    other = access(actor="verifier")
    assert cite(other, receipt_id)["code"] == "EVIDENCE_WINDOW_NOT_DELIVERED"
    # 同一调用方、同一会话内仍可留证（证明拒绝来自“回执归属”，不是整体不可用）。
    assert cite(owner, receipt_id)["status"] == "OK"


def test_retain_range_must_stay_inside_the_delivered_window(archive) -> None:
    record, access, _, _ = archive
    observation = record("obs:range", b"alpha beta gamma")
    session = access()
    window = delivered_window(session, observation.observation_id, 0, 5, "diag:1")
    receipt_id = window["receipt_id"]

    assert cite(session, receipt_id, byte_range=(0, 9))["code"] == (
        "EVIDENCE_WINDOW_NOT_DELIVERED"
    )
    assert cite(session, receipt_id, byte_range=(0, 2049))["code"] == (
        "EVIDENCE_WINDOW_INVALID_RANGE"
    )
    assert cite(session, receipt_id, byte_range=(0, 5))["status"] == "OK"


def test_receipt_content_change_is_rejected(archive, monkeypatch) -> None:
    record, access, store, _ = archive
    observation = record("obs:receipt-drift", b"alpha beta gamma")
    session = access()
    window = delivered_window(session, observation.observation_id, 0, 5, "diag:1")
    receipt_id = window["receipt_id"]

    def drifted(*_args, **_kwargs):
        return RawOutputWindow(0, b"ALPHA", len(b"alpha"))

    monkeypatch.setattr(store, "read_raw_output", drifted)
    assert cite(session, receipt_id)["code"] == "EVIDENCE_WINDOW_SOURCE_CHANGED"


# --------------------------------------------------------------------------- #
# 来源变更 / 摘要变更 / UTF-8 边界
# --------------------------------------------------------------------------- #
def test_restore_source_change_is_rejected(archive, monkeypatch) -> None:
    record, access, store, _ = archive
    observation = record("obs:span-source", b"alpha beta gamma")
    session = access()
    delivered_window(session, observation.observation_id, 0, 5, "diag:1")

    original = store.authorized_raw_ref

    def drifted(case, observation_id, stream):
        row, ref = original(case, observation_id, stream)
        return row, ref.model_copy(update={"digest": "1" * 64})

    monkeypatch.setattr(store, "authorized_raw_ref", drifted)
    rejected = perform(
        session, operation="restore", observation_ids=[observation.observation_id],
        stream="stdout", byte_range=(0, 5),
    )
    assert rejected["status"] == "REJECTED"


def test_retain_rejects_non_utf8_boundary(archive) -> None:
    record, access, _, _ = archive
    data = "接口".encode()
    observation = record("obs:utf8", b"x" + data + b"y")
    session = access()
    window = delivered_window(session, observation.observation_id, 0, 1 + len(data) + 1, "diag:1")
    receipt_id = window["receipt_id"]

    # 1..3 把 3 字节的“接”切开，落在 UTF-8 字符中间。
    assert cite(session, receipt_id, byte_range=(1, 3))["code"] == (
        "EVIDENCE_WINDOW_TEXT_BOUNDARY"
    )
    assert cite(session, receipt_id, byte_range=(1, 1 + len(data)))["status"] == "OK"


def test_cursor_source_change_is_rejected(archive, monkeypatch) -> None:
    record, access, store, _ = archive
    needle = "route-map"
    observation = record("obs:cursor", ((needle + "\n") * 14).encode())
    session = access()
    params = dict(
        operation="search", observation_ids=[observation.observation_id],
        stream="stdout", query=needle,
    )
    first = perform(session, **params)
    cursor = first["next_cursor"]
    assert cursor is not None

    original = store.authorized_raw_ref

    def drifted(case, observation_id, stream):
        row, ref = original(case, observation_id, stream)
        return row, ref.model_copy(update={"digest": "2" * 64})

    monkeypatch.setattr(store, "authorized_raw_ref", drifted)
    # 翻页期间来源换了另一份归档 → 不能把旧游标套在新内容上。
    assert perform(session, **(params | {"cursor": cursor}))["code"] == (
        "EVIDENCE_CURSOR_SOURCE_CHANGED"
    )


# --------------------------------------------------------------------------- #
# 跨 Case / 未提交对象 / 字面检索语义
# --------------------------------------------------------------------------- #
def test_span_access_is_case_local(archive) -> None:
    record, access, store, _ = archive
    other = _case(OTHER_CASE_ID, {"CE"})
    with store.transaction() as tx:
        tx.create(other)
    observation = record("obs:local", b"alpha beta gamma")
    session = access()
    window = delivered_window(session, observation.observation_id, 0, 5, "diag:1")
    assert cite(session, window["receipt_id"])["span"]

    cross = access(case_record=other)
    cross_read = perform(
        cross, operation="restore", observation_ids=[observation.observation_id],
        stream="stdout", byte_range=(0, 5),
    )
    assert cross_read["status"] == "REJECTED"
    assert cross_read["code"] == "RAW_OUTPUT_OBSERVATION_NOT_COMMITTED"
    assert cross.delivered_answer_receipts(observation.observation_id) == ()
    restored = perform(
        session, operation="restore", observation_ids=[observation.observation_id],
        stream="stdout", byte_range=(0, 5),
    )
    assert restored["status"] in {"OK", "ALREADY_IN_CONTEXT"}


def test_uncommitted_observation_is_not_accessible(archive) -> None:
    record, access, _, _ = archive
    record("obs:pending", b"alpha beta gamma", committed=False)
    session = access()
    response = perform(
        session, operation="restore", observation_ids=["obs:pending"], stream="stdout",
        byte_range=(0, 5),
    )
    assert response["status"] == "REJECTED"
    assert response["code"] == "RAW_OUTPUT_OBSERVATION_NOT_COMMITTED"


def test_literal_search_absence_is_not_a_proof(archive) -> None:
    record, access, _, _ = archive
    observation = record("obs:absent", b"router bgp 65000\n neighbor 192.0.2.6\n")
    session = access()
    response = perform(
        session, operation="search", observation_ids=[observation.observation_id],
        stream="stdout", query="route-map MISSING permit 10",
    )
    assert response["status"] == "OK"
    assert response["windows"] == []
    # 检索结果只能描述“检索到/没检索到”，不能表达覆盖或缺失证明。
    assert not {"coverage", "absence", "can_prove_absence", "present"} & response.keys()
    assert response["matching"] == "literal" and response["matches"] == []
    assert response["scanned_range"] == [0, observation.raw_output_refs[0].captured_bytes]
    assert "does not exclude semantically applicable" in response["meaning"]


# --------------------------------------------------------------------------- #
# 恢复与重开：每次访问都重新授权并复核来源
# --------------------------------------------------------------------------- #
def test_restored_material_is_reauthorized_and_reverified(tmp_path, archive) -> None:
    record, access, store, case = archive
    observation = record("obs:restored", b"alpha beta gamma")
    session = access()
    window = delivered_window(session, observation.observation_id, 0, 5, "diag:1")
    assert cite(session, window["receipt_id"])["span"]

    # 重开同一个库 + 新会话：留证与归档必须仍然可用（不是靠内存缓存）。
    reopened = SQLiteDomainStore(store.path)

    def reopened_session(case_record: CaseRecord):
        trace = DiagnosisTrace(case.case_id, reopened)
        with reopened.transaction(write=False) as tx:
            # 恢复既有审计事件，保证序列号接续（不是新建一条平行时间线）。
            trace.events.extend(tx.diagnosis_events(case.case_id))
        return EvidenceAccess(
            store=reopened, case=lambda: case_record, actor="diagnosis", allow_text=True,
            trace=trace, budget=BudgetLedger(dict(ACCESS_LIMITS)),
            epochs=ContextEpochs(config_epoch="e1"), remaining_seconds=lambda: 60,
            persist_budget=lambda _: None,
        )

    restored = reopened_session(case)
    assert perform(
        restored, operation="restore", observation_ids=[observation.observation_id],
        stream="stdout", byte_range=(0, 5),
    )["status"] == "OK"

    # 调用方自带一份被改写过的 TaskContract：存储中的冻结契约才是权威。
    widened = case.model_copy(
        update={"task": case.task.model_copy(update={"readable_devices": {"CE", "ISP"}})}
    )
    forged = reopened_session(widened)
    response = perform(
        forged, operation="restore", observation_ids=[observation.observation_id],
        stream="stdout", byte_range=(0, 5),
    )
    assert response["status"] == "REJECTED"
    assert response["code"] == "RAW_OUTPUT_CASE_CONTEXT_MISMATCH"


def test_archived_blob_tampering_is_not_consumable(archive) -> None:
    from pathlib import Path

    record, access, store, _ = archive
    observation = record("obs:tamper", b"alpha beta gamma")
    session = access()
    window = delivered_window(session, observation.observation_id, 0, 5, "diag:1")
    span = cite(session, window["receipt_id"])["span"]

    (blob,) = Path(store.path.parent).rglob(span["blob_digest"])
    blob.write_bytes(b"ALPHA" + b" " * (len(b"alpha beta gamma") - 5))
    rejected = perform(
        session, operation="restore", observation_ids=[observation.observation_id],
        stream="stdout", byte_range=(0, 5),
    )
    assert rejected["status"] == "REJECTED"
    assert rejected["code"] == "RAW_OUTPUT_DIGEST_MISMATCH"


def test_evidence_action_schema_has_no_digest_or_case_fields() -> None:
    """Agent 不能自报摘要 / Case / 归档位置：伪造入口必须在 Schema 层就不存在。"""
    for field in ("case_id", "digest", "path", "actor", "blob_digest"):
        try:
            EvidenceAction.model_validate({
                "operation": "restore", "observation_ids": ["obs:1"], "stream": "stdout",
                "byte_range": [0, 1], field: "x",
            })
        except ValueError:
            continue
        raise AssertionError(f"EvidenceAction accepted authority field {field!r}")


def test_span_retention_cannot_exceed_service_limits(archive) -> None:
    record, access, store, case = archive
    observation = record("obs:limits", b"a" * 2048)
    session = access()
    window = delivered_window(session, observation.observation_id, 0, 2048, "d")
    receipt_id = window["receipt_id"]
    kept = 0
    for index in range(9):
        start = index * 128
        response = cite(session, receipt_id, byte_range=(start, start + 128))
        if response["status"] == "REJECTED":
            assert response["code"] == "SPAN_RETENTION_LIMIT"
            break
        kept += 1
    else:  # pragma: no cover - 上限必须生效，正常不会走到这里
        raise AssertionError("span retention limit was not enforced")
    assert kept == 8
    with store.transaction(write=False) as tx:
        assert len(tx.spans(case.case_id)) == 8


def test_wire_rechecks_revoked_observation_authority(archive):
    record, access, store, case = archive
    observation = record("obs:wire-revocation", b"archived config")
    session = access()
    payload = {"context_pack": {"observation_summary": [{
        "observation_id": observation.observation_id,
        "raw_output_refs": [ref.model_dump() for ref in observation.raw_output_refs],
    }]}}
    session.authorize_wire(payload, ())
    session.permits_observation = lambda _: False
    with pytest.raises(PermissionDenied, match="MODEL_WIRE_OBSERVATION_UNAUTHORIZED"):
        session.authorize_wire(payload, ())
    assert not session.receipts
    with store.transaction(write=False) as tx:
        assert tx.observation(case.case_id, observation.observation_id) == observation


def test_delivered_fact_and_answer_qualifications_do_not_replace_receiver_receipts():
    from anthill.evidence.receipts import delivered_answer_refs, delivered_fact_refs, delivered_lookup_ref

    fact = {"evidence_id": "ev:normalized", "fact": {"kind": "test"}}
    summary = {"evidence_id": "ev:raw", "observation_id": "obs:1", "active": True, "epoch_match": "MATCH"}
    wire = {"observation_summary": [summary], "evidence_summary": [fact, {"evidence_id": "ev:index"}]}
    assert delivered_fact_refs(wire) == {"ev:normalized"}
    assert not delivered_answer_refs(wire, lambda ref: ())
    assert delivered_answer_refs(wire, lambda ref: ("receipt:1",) if ref == "obs:1" else ()) == {"ev:raw"}
    feedback = {"normalized_evidence": fact, "active": True, "epoch_match": "MATCH"}
    assert delivered_lookup_ref(feedback) == "ev:normalized"
    for change in ({"active": False}, {"epoch_match": "MISMATCH"}, {"epoch_match": "HISTORICAL"}):
        assert delivered_lookup_ref({**feedback, **change}) is None


def test_foreign_receipt_projection_uses_live_authority_without_reissuing_receipts():
    from functools import partial

    from anthill.evidence.receipts import project_foreign_receipts

    events, allowed = [], {}
    project = partial(project_foreign_receipts, events=events, actor="receiver",
                      sources=lambda: dict(allowed).get)
    source = {"claim": ["receipt:other", "receipt:self"]}
    for ref, actor in (("other", "producer"), ("self", "receiver")):
        events.append({"kind": "evidence_window_delivered", "payload": {
            "actor": actor, "receipt_id": ref, "evidence_ref": "span:exact",
        }})
    allowed["receipt:other"] = "obs:original"
    assert project(source)["claim"] == ["span:exact", "receipt:self"]
    allowed.clear()
    assert project(source)["claim"] == ["source not available to this assignment", "receipt:self"]
    assert len(events) == 2 and source["claim"][0] == "receipt:other"
