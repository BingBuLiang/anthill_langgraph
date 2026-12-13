"""单条证据的时间语义、版本、失效和 SQLite 回放。

采集窗口只描述查询执行时间，不能证明状态在该窗口内持续成立。
"""

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from anthill.evidence.status import (
    CoverageCompleteness,
    EvidenceOrigin,
    NegativeProofStatus,
    ObservationStatus,
    TargetTimeSemantics,
)
from anthill.evidence.records import (
    Coverage,
    EvaluationContext,
    EvidenceRecord,
    VersionAnchor,
)
from anthill.evidence.applicability import (
    EvidenceApplicability,
    assess_applicability,
)
from anthill.evidence.ledger import (
    InMemoryEvidenceLedger,
    InvalidationKind,
    supersede_stale_evidence,
)
from anthill.evidence.observation_records import (
    ObservationRecord,
    observation_version_scope,
)

TIME = datetime(2026, 1, 20, 12, 0, tzinfo=UTC)
DIGEST_1 = "sha256:" + "a" * 64
DIGEST_2 = "sha256:" + "b" * 64

COVERAGE = Coverage(
    completeness=CoverageCompleteness.COMPLETE,
    domain="net",
    negative_proof=NegativeProofStatus.CLOSED_WORLD,
)


def _record(
    evidence_id: str,
    *,
    subject: str = "CE",
    observed_at: datetime = TIME,
    config_epoch: str | None = "C1",
    state_epoch: str | None = "S1",
    version_scope: str | None = "device:CE",
    observation_id: str = "obs:1",
    digest: str | None = None,
    semantic_model_version: str = "m1",
    parser_version: str = "p1",
    collection_started_at: datetime | None = None,
    collection_ended_at: datetime | None = None,
    origin: EvidenceOrigin = EvidenceOrigin.OBSERVED_STATE,
    capability: str = "cap",
    case_id: str = "case-1",
) -> EvidenceRecord:
    """构造一条可直接用于适用性判定的证据记录（不经过能力解释器）。"""
    return EvidenceRecord(
        evidence_id=evidence_id,
        observation_id=observation_id,
        case_id=case_id,
        subject_key=subject,
        fact={"key": "value"},
        coverage=COVERAGE,
        version=VersionAnchor(
            config_epoch=config_epoch,
            state_epoch=state_epoch,
            observed_at=observed_at,
            collection_started_at=collection_started_at,
            collection_ended_at=collection_ended_at,
            version_scope=version_scope,
        ),
        origin=origin,
        capability=capability,
        parser_version=parser_version,
        semantic_model_version=semantic_model_version,
        source_config_digest=digest,
    )


def _config_record(evidence_id: str, observation_id: str, digest: str) -> EvidenceRecord:
    """显式配置证据（携带 `source_config_digest`），供取代判定使用。"""
    return _record(
        evidence_id,
        observation_id=observation_id,
        digest=digest,
        origin=EvidenceOrigin.EXPLICIT_CONFIG,
    )


def _context(
    *,
    config_epoch: str | None = "C1",
    state_epoch: str | None = "S1",
    semantic_model_version: str = "m1",
    target_time: datetime | None = None,
    target_time_end: datetime | None = None,
    target_time_semantics: TargetTimeSemantics = TargetTimeSemantics.CURRENT,
) -> EvaluationContext:
    return EvaluationContext(
        config_epoch=config_epoch,
        state_epoch=state_epoch,
        semantic_model_version=semantic_model_version,
        target_time=target_time,
        target_time_end=target_time_end,
        target_time_semantics=target_time_semantics,
    )


# ---------------------------------------------------------------------------
# A. 版本锚点 / 查询窗口 / 作用域
# ---------------------------------------------------------------------------


def test_A1_version_anchor_rejects_inverted_collection_window() -> None:
    """A1：查询窗口（若给出）必须非空且起始不晚于结束。"""
    with pytest.raises(ValidationError):
        _record(
            "e1",
            collection_started_at=TIME + timedelta(seconds=5),
            collection_ended_at=TIME,
        )
    # 只给一边、或顺序正确，都合法。
    started = _record("e2", collection_started_at=TIME, collection_ended_at=None)
    assert started.version.collection_started_at == TIME
    ordered = _record(
        "e3", collection_started_at=TIME, collection_ended_at=TIME + timedelta(seconds=1)
    )
    assert ordered.version.collection_ended_at is not None


def test_A2_observation_carries_query_window_and_scope() -> None:
    """A2：`ObservationRecord` 采集窗口/设备作用域可随读取落地，且窗口≠有效区间。"""
    record = ObservationRecord(
        observation_id="obs:1",
        request_id="req:1",
        case_id="case-1",
        device="CE",
        operation="READ_BGP_ROUTE",
        status=ObservationStatus.SUCCEEDED,
        collected_at=TIME,
        collection_started_at=TIME - timedelta(milliseconds=20),
        collection_ended_at=TIME,
    )
    assert record.collection_started_at is not None
    assert record.collection_started_at < record.collected_at
    assert observation_version_scope(record) == "device:CE"
    assert observation_version_scope(record.model_copy(update={"device": ""})) is None
    with pytest.raises(ValidationError):
        ObservationRecord(
            observation_id="obs:2",
            request_id="req:2",
            case_id="case-1",
            device="CE",
            operation="READ_BGP_ROUTE",
            status=ObservationStatus.SUCCEEDED,
            collected_at=TIME,
            collection_started_at=TIME + timedelta(seconds=1),
            collection_ended_at=TIME,
        )


def test_A3_anchor_propagates_query_window_and_scope() -> None:
    """A3：版本锚点的查询窗口/作用域与观测同源同形（证据锚点不丢失物理窗口）。"""
    record = _record(
        "e1",
        observed_at=TIME,
        version_scope="device:CE",
        collection_started_at=TIME - timedelta(milliseconds=20),
        collection_ended_at=TIME,
    )
    assert record.version.observed_at == TIME
    assert record.version.collection_started_at is not None
    assert record.version.collection_ended_at is not None
    assert record.version.version_scope == "device:CE"


# ---------------------------------------------------------------------------
# B. 目标时间语义
# ---------------------------------------------------------------------------


def test_B1_current_semantics_imposes_no_exact_time_gate() -> None:
    """B1：`target_time=None`（默认 `CURRENT`）不施加精确时间约束。"""
    record = _record("e1", observed_at=TIME)
    assert (
        assess_applicability(record, _context(), case_id="case-1", subject_key="CE")
        is EvidenceApplicability.APPLICABLE
    )


def test_B2_at_instant_requires_exact_collection_time() -> None:
    """B2：只给 `target_time`（精确瞬态）必须与采集完成时间完全一致。"""
    record = _record("e1", observed_at=TIME)
    assert (
        assess_applicability(
            record, _context(target_time=TIME), case_id="case-1", subject_key="CE"
        )
        is EvidenceApplicability.APPLICABLE
    )
    assert (
        assess_applicability(
            record,
            _context(target_time=TIME + timedelta(seconds=1)),
            case_id="case-1",
            subject_key="CE",
        )
        is EvidenceApplicability.NOT_APPLICABLE
    )


def test_B3_within_window_accepts_any_observation_inside() -> None:
    """B3：`WITHIN_WINDOW`：窗口内被观测即可对齐；窗口外不适用。"""
    record = _record("e1", observed_at=TIME)
    ctx = _context(
        target_time=TIME - timedelta(seconds=10),
        target_time_end=TIME + timedelta(seconds=10),
        target_time_semantics=TargetTimeSemantics.WITHIN_WINDOW,
    )
    assert (
        assess_applicability(record, ctx, case_id="case-1", subject_key="CE")
        is EvidenceApplicability.APPLICABLE
    )
    outside = _context(
        target_time=TIME + timedelta(seconds=30),
        target_time_end=TIME + timedelta(seconds=40),
        target_time_semantics=TargetTimeSemantics.WITHIN_WINDOW,
    )
    assert (
        assess_applicability(record, outside, case_id="case-1", subject_key="CE")
        is EvidenceApplicability.NOT_APPLICABLE
    )


def test_B4_collection_window_does_not_prove_continuous_state() -> None:
    """B4：`HOLDS_THROUGHOUT` 需要覆盖整个目标窗口的查询窗口，否则保持 UNKNOWN。"""
    target = _context(
        target_time=TIME - timedelta(seconds=5),
        target_time_end=TIME + timedelta(seconds=5),
        target_time_semantics=TargetTimeSemantics.HOLDS_THROUGHOUT,
    )
    point = _record("e1", observed_at=TIME)  # 没有查询窗口
    assert (
        assess_applicability(point, target, case_id="case-1", subject_key="CE")
        is EvidenceApplicability.UNKNOWN
    )
    partial = _record(
        "e2",
        observed_at=TIME,
        collection_started_at=TIME - timedelta(seconds=2),
        collection_ended_at=TIME + timedelta(seconds=2),
    )
    assert (
        assess_applicability(partial, target, case_id="case-1", subject_key="CE")
        is EvidenceApplicability.UNKNOWN
    )
    covering = _record(
        "e3",
        observed_at=TIME,
        collection_started_at=TIME - timedelta(seconds=10),
        collection_ended_at=TIME + timedelta(seconds=10),
    )
    assert (
        assess_applicability(covering, target, case_id="case-1", subject_key="CE")
        is EvidenceApplicability.UNKNOWN
    )


def test_B5_coexistent_and_window_shape_dispatch() -> None:
    """B5：`COEXISTENT` 单条对齐按窗口内观测；终点存在即进入窗口语义（按形状分发）。"""
    record = _record("e1", observed_at=TIME)
    coexist = _context(
        target_time=TIME - timedelta(seconds=5),
        target_time_end=TIME + timedelta(seconds=5),
        target_time_semantics=TargetTimeSemantics.COEXISTENT,
    )
    assert (
        assess_applicability(record, coexist, case_id="case-1", subject_key="CE")
        is EvidenceApplicability.APPLICABLE
    )
    # 只给终点（start 由窗口语义兜底为 None 的情况不允许）——形状分派：
    # 给出 target_time_end 即视为窗口；此处终点都显式给出 start 保证合法。
    window = _context(
        target_time=TIME,
        target_time_end=TIME + timedelta(seconds=5),
        target_time_semantics=TargetTimeSemantics.WITHIN_WINDOW,
    )
    assert (
        assess_applicability(record, window, case_id="case-1", subject_key="CE")
        is EvidenceApplicability.APPLICABLE
    )


def test_B6_target_window_model_must_be_ordered() -> None:
    """B6：`EvaluationContext` 同时给出目标窗口时起点不能晚于终点。"""
    with pytest.raises(ValidationError):
        _context(
            target_time=TIME + timedelta(seconds=5),
            target_time_end=TIME,
            target_time_semantics=TargetTimeSemantics.WITHIN_WINDOW,
        )


# ---------------------------------------------------------------------------
# C. 三值适用性与未知语义
# ---------------------------------------------------------------------------


def test_C1_unknown_epoch_is_never_a_wildcard() -> None:
    """C1：任一版本维度为 `None`（未知）→ `UNKNOWN`，绝不 `APPLICABLE`。"""
    record = _record("e1")
    cases = (
        (_context(config_epoch=None), _record("e:cfg-none", config_epoch=None)),
        (_context(state_epoch=None), _record("e:st-none", state_epoch=None)),
    )
    for unknown_target, unknown_record in cases:
        assert (
            assess_applicability(
                record, unknown_target, case_id="case-1", subject_key="CE"
            )
            is EvidenceApplicability.UNKNOWN
        )
        assert (
            assess_applicability(
                unknown_record, _context(), case_id="case-1", subject_key="CE"
            )
            is EvidenceApplicability.UNKNOWN
        )


def test_C2_explicit_version_conflict_is_not_applicable() -> None:
    """C2：双方都明确给出且不等的版本 → `NOT_APPLICABLE`（确定的冲突，不再未知）。"""
    record = _record("e1")
    for wrong_target in (_context(config_epoch="C2"), _context(state_epoch="S2")):
        assert (
            assess_applicability(
                record, wrong_target, case_id="case-1", subject_key="CE"
            )
            is EvidenceApplicability.NOT_APPLICABLE
        )


def test_C3_case_or_subject_mismatch_is_not_applicable() -> None:
    """C3：跨 Case 或主体键不同 → 绝对不可复用（`NOT_APPLICABLE`）。"""
    record = _record("e1")
    assert (
        assess_applicability(
            record,
            _context(),
            case_id=record.case_id,
            subject_key="other-vrf",
        )
        is EvidenceApplicability.NOT_APPLICABLE
    )
    assert (
        assess_applicability(
            record, _context(), case_id="case-2", subject_key=record.subject_key
        )
        is EvidenceApplicability.NOT_APPLICABLE
    )


def test_C4_context_mismatch_is_not_a_global_invalidation() -> None:
    """C4：单次上下文不匹配（时间/Epoch 不契合）不是失效事件（`CONTEXT_MISMATCH` 不进账本）。"""
    record = _record("e1")
    ledger = InMemoryEvidenceLedger()
    ledger.append_once(record)
    assert (
        assess_applicability(
            record,
            _context(target_time=TIME + timedelta(hours=1)),
            case_id="case-1",
            subject_key="CE",
        )
        is EvidenceApplicability.NOT_APPLICABLE
    )
    # 该证据仍完全有效（没有任何失效事件），只是对那个别的上下文不适用。
    assert ledger.invalidations(record.evidence_id) == ()
    assert ledger.find("case-1", "CE") == (record,)
    assert InvalidationKind.CONTEXT_MISMATCH.value == "context-mismatch"


# ---------------------------------------------------------------------------
# F. 生命周期失效
# ---------------------------------------------------------------------------


def test_F1_supersede_only_on_confirmed_version_change() -> None:
    """F1：只在确认的 digest/state 变化时发 `SUPERSEDED`；无确认变化不发事件。"""
    ledger = InMemoryEvidenceLedger()
    old = _config_record("ev:1", "obs:1", DIGEST_1)
    ledger.append_once(old)
    assert (
        supersede_stale_evidence(ledger, case_id="case-1", new_records=[]) == ()
    )
    # 相同 digest：不构成变化。
    same = _config_record("ev:2", "obs:2", DIGEST_1)
    ledger.append_once(same)
    assert (
        supersede_stale_evidence(ledger, case_id="case-1", new_records=[same]) == ()
    )
    # digest 缺失：无法确认变化 → 不发事件。
    none_digest = _record("ev:3", observation_id="obs:3", digest=None)
    ledger.append_once(none_digest)
    assert (
        supersede_stale_evidence(ledger, case_id="case-1", new_records=[none_digest]) == ()
    )


def test_F2_supersede_records_event_and_keeps_history() -> None:
    """F2：确认变化→旧证据被取代；默认查询排除失效，历史检索仍可见（失效≠删除）。"""
    ledger = InMemoryEvidenceLedger()
    old = _config_record("ev:old", "obs:1", DIGEST_1)
    ledger.append_once(old)
    new = _config_record("ev:new", "obs:2", DIGEST_2)
    ledger.append_once(new)
    events = supersede_stale_evidence(ledger, case_id="case-1", new_records=[new])
    assert len(events) == 1
    event = events[0]
    assert event.kind is InvalidationKind.SUPERSEDED
    assert event.evidence_id == old.evidence_id
    assert event.superseded_by == new.evidence_id
    assert event.scope == new.subject_key
    assert event.related_observation_id == new.observation_id
    assert ledger.find("case-1", "CE") == (new,)
    assert {r.evidence_id for r in ledger.find("case-1", "CE", include_invalid=True)} == {
        "ev:old",
        "ev:new",
    }
    assert ledger.get("ev:old") is not None


def test_F3_supersede_is_idempotent() -> None:
    """F3：重复触发相同取代不重复追加事件（幂等，append-only）。"""
    ledger = InMemoryEvidenceLedger()
    old = _record("ev:old", observation_id="obs:1", digest=DIGEST_1)
    ledger.append_once(old)
    new = _record("ev:new", observation_id="obs:2", digest=DIGEST_2)
    ledger.append_once(new)
    first = supersede_stale_evidence(ledger, case_id="case-1", new_records=[new])
    second = supersede_stale_evidence(ledger, case_id="case-1", new_records=[new])
    assert len(first) == 1
    assert second == ()
    assert len(ledger.invalidations(old.evidence_id)) == 1


def test_F4_invalidation_persists_in_sqlite_and_is_recoverable(
    tmp_path,
) -> None:
    """F4：失效事件随证据落库（SQLite-recoverable），恢复后不含失效记录，历史可审计。"""
    from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
    from anthill.case.records import CaseRecord, DiagnosisGoal, TaskContract

    store = SQLiteDomainStore(tmp_path / "state.sqlite3")
    task = TaskContract(
        question="BGP peer is down.",
        goal=DiagnosisGoal.single_symptom("BGP peer is down."),
        readable_devices=frozenset({"CE"}),
    )
    old = _config_record("ev:old", "obs:1", DIGEST_1)
    new = _config_record("ev:new", "obs:2", DIGEST_2)

    ledger = InMemoryEvidenceLedger()
    ledger.append_once(old)
    ledger.append_once(new)
    event = supersede_stale_evidence(ledger, case_id="case-1", new_records=[new])[0]

    with store.transaction() as tx:
        tx.create(CaseRecord(case_id="case-1", task=task))
        tx.append_observation(
            ObservationRecord(
                observation_id="obs:1",
                request_id="req:1",
                case_id="case-1",
                device="CE",
                operation="READ_BGP_ROUTE",
                status=ObservationStatus.SUCCEEDED,
                collected_at=TIME,
            )
        )
        tx.append_observation(
            ObservationRecord(
                observation_id="obs:2",
                request_id="req:2",
                case_id="case-1",
                device="CE",
                operation="READ_BGP_ROUTE",
                status=ObservationStatus.SUCCEEDED,
                collected_at=TIME + timedelta(seconds=5),
            )
        )
        tx.append_evidence(old)
        tx.append_evidence(new)
        tx.append_invalidation("case-1", event)

    # 同一事务/新连接读回：默认只读活跃证据，历史通过 include_invalid 审计。
    with store.transaction(write=False) as tx:
        active = {r.evidence_id for r in tx.evidence("case-1")}
        everything = {r.evidence_id for r in tx.evidence("case-1", include_invalid=True)}
        restored = tx.invalidations("case-1", old.evidence_id)
    assert active == {"ev:new"}
    assert everything == {"ev:old", "ev:new"}
    assert len(restored) == 1
    assert restored[0].kind is InvalidationKind.SUPERSEDED
    assert restored[0].superseded_by == "ev:new"

    # 既有 3 参数写法仍可用（兼容既有调用点）。
    with store.transaction() as tx:
        tx.mark_evidence_invalid("case-1", "ev:new", "epoch changed")
    with store.transaction(write=False) as tx:
        marked = tx.invalidations("case-1", "ev:new")
    assert len(marked) == 1
    assert marked[0].reason == "epoch changed"
