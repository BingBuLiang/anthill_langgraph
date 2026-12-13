r"""anthill L2 P1：证据时空模型与生命周期 —— §8 验收矩阵（23 项）。

本文件是 P1（“证据时空模型与生命周期”）的 §8 验收载体，共 23 个验收项，
**既证明合法组合能通过，也证明不安全组合会被拒绝/保持未知**。验收项与
`docs/anthill_L2_P1_证据时空模型与生命周期_实施报告.md` 的矩阵一一对应：

- A. 版本锚点与查询窗口（`VersionAnchor` / `ObservationRecord` / 传播）
- B. 目标时间语义（`CURRENT` / `AT_INSTANT` / `WITHIN_WINDOW` /
  `HOLDS_THROUGHOUT` / `COEXISTENT`）
- C. 三值适用性与未知语义（未知 ≠ 通配；上下文不适用 ≠ 全局失效）
- D. 联合场景 A–E（`assess_joint_applicability`）
- E. 集合级 bundle 兼容性（整组共同基础，而非两两配对）
- F. 生命周期失效（`supersede_stale_evidence` / 幂等 / `include_invalid` /
  SQLite 持久化与恢复）

**死契约**（本文件不放松的边界）：

1. 三值永远保留：从未为了“放行”而把 `UNKNOWN`/`NOT_APPLICABLE` 改成
   `APPLICABLE`；未知 Epoch 绝不是通配符。
2. 查询窗口 ≠ 事实有效区间：`collection_started_at/ended_at` 只描述查询执行，
   只有 `HOLDS_THROUGHOUT` 且查询窗口覆盖目标窗口才构成“贯穿”的连续性依据。
3. 失效 ≠ 删除：`include_invalid=True` 永远能审计到历史；`CONTEXT_MISMATCH`
   不作为失效事件写进账本（那是适用性判据的职责）。
4. 集合级联合要求“整组共同瞬间”，不靠两两配对传推。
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
    JointEvidenceKind,
    assess_applicability,
    assess_bundle_compatibility,
    assess_joint_applicability,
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


def test_B4_holds_throughout_needs_covering_collection_window() -> None:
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
        is EvidenceApplicability.APPLICABLE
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
# D. 联合场景 A–E
# ---------------------------------------------------------------------------


def test_D1_scenario_A_same_subject_slice() -> None:
    """D1（A-slice）：同主体同瞬时切片才可联合；不同瞬间→UNKNOWN；显式冲突→NOT_APPLICABLE。"""
    left = _record("e:l")
    same = _record("e:s", observed_at=TIME)
    another_time = _record("e:t", observed_at=TIME + timedelta(seconds=1))
    conflict = _record("e:c", state_epoch="S2")
    other_parser = _record("e:p", parser_version="p2")

    assert (
        assess_joint_applicability(left, same)
        is EvidenceApplicability.APPLICABLE
    )
    assert (
        assess_joint_applicability(left, another_time)
        is EvidenceApplicability.UNKNOWN
    )
    assert (
        assess_joint_applicability(left, conflict)
        is EvidenceApplicability.NOT_APPLICABLE
    )
    assert (
        assess_joint_applicability(left, other_parser)
        is EvidenceApplicability.NOT_APPLICABLE
    )
    assert (
        assess_joint_applicability(
            left, _record("e:o", subject="PE"), kind=JointEvidenceKind.SAME_SUBJECT_SLICE
        )
        is EvidenceApplicability.NOT_APPLICABLE
    )


def test_D2_scenario_A_config_snapshot() -> None:
    """D2（A-config）：同一份配置快照（同观察+同非空 digest）允许不同主体联合。"""
    left = _record("e:l", subject="PE1", observation_id="obs:x", digest=DIGEST_1)
    same = _record("e:s", subject="PE2", observation_id="obs:x", digest=DIGEST_1)
    diff_digest = _record("e:d", subject="PE2", observation_id="obs:x", digest=DIGEST_2)
    unknown = _record("e:u", subject="PE2", observation_id="obs:x", digest=None)
    other_obs = _record("e:o", subject="PE2", observation_id="obs:y", digest=DIGEST_1)

    assert (
        assess_joint_applicability(left, same, kind=JointEvidenceKind.CONFIG_SNAPSHOT)
        is EvidenceApplicability.APPLICABLE
    )
    assert (
        assess_joint_applicability(
            left, diff_digest, kind=JointEvidenceKind.CONFIG_SNAPSHOT
        )
        is EvidenceApplicability.NOT_APPLICABLE
    )
    assert (
        assess_joint_applicability(left, unknown, kind=JointEvidenceKind.CONFIG_SNAPSHOT)
        is EvidenceApplicability.UNKNOWN
    )
    assert (
        assess_joint_applicability(left, other_obs, kind=JointEvidenceKind.CONFIG_SNAPSHOT)
        is EvidenceApplicability.NOT_APPLICABLE
    )


def test_D3_scenario_B_same_device_config_state() -> None:
    """D3（B）：同设备的配置+运行状态需要共同瞬间；无共同瞬间→UNKNOWN。"""
    config = _record("e:cfg", origin=EvidenceOrigin.EXPLICIT_CONFIG, capability="readcfg")
    state = _record("e:st", capability="readstate")
    later = _record("e:later", observed_at=TIME + timedelta(seconds=2))
    assert (
        assess_joint_applicability(
            config, state, kind=JointEvidenceKind.SAME_DEVICE_CONFIG_STATE
        )
        is EvidenceApplicability.APPLICABLE
    )
    assert (
        assess_joint_applicability(
            config, later, kind=JointEvidenceKind.SAME_DEVICE_CONFIG_STATE
        )
        is EvidenceApplicability.UNKNOWN
    )


def test_D4_scenario_C_cross_device_config() -> None:
    """D4（C）：跨设备结构性配置靠同一部署级 `config_epoch` + 共同瞬间联合。"""
    sw1 = _record("e:sw1", subject="SW1", version_scope="device:SW1", config_epoch="LAB:1")
    sw2 = _record("e:sw2", subject="SW2", version_scope="device:SW2", config_epoch="LAB:1")
    missing = _record("e:m", subject="SW2", version_scope="device:SW2", config_epoch=None)
    conflict = _record(
        "e:c", subject="SW2", version_scope="device:SW2", config_epoch="LAB:2"
    )
    assert (
        assess_joint_applicability(sw1, sw2, kind=JointEvidenceKind.CROSS_DEVICE_CONFIG)
        is EvidenceApplicability.APPLICABLE
    )
    assert (
        assess_joint_applicability(sw1, missing, kind=JointEvidenceKind.CROSS_DEVICE_CONFIG)
        is EvidenceApplicability.UNKNOWN
    )
    assert (
        assess_joint_applicability(sw1, conflict, kind=JointEvidenceKind.CROSS_DEVICE_CONFIG)
        is EvidenceApplicability.NOT_APPLICABLE
    )


def test_D5_scenario_D_cross_device_transient_dual_master() -> None:
    """D5（D）：跨设备瞬态（VRRP 双主）需要共同瞬间 + 稳定 `state_epoch` 基线。"""
    sw1 = _record("e:sw1", subject="SW1", version_scope="device:SW1", state_epoch="BASE:1")
    sw2 = _record("e:sw2", subject="SW2", version_scope="device:SW2", state_epoch="BASE:1")
    other_baseline = _record(
        "e:o", subject="SW2", version_scope="device:SW2", state_epoch="BASE:2"
    )
    no_instant = _record(
        "e:n",
        subject="SW2",
        version_scope="device:SW2",
        state_epoch="BASE:1",
        observed_at=TIME + timedelta(seconds=3),
    )
    assert (
        assess_joint_applicability(
            sw1, sw2, kind=JointEvidenceKind.CROSS_DEVICE_TRANSIENT
        )
        is EvidenceApplicability.APPLICABLE
    )
    # 不同基线的角色变化不是“可联合的双主”——这正是要防的误报。
    assert (
        assess_joint_applicability(
            sw1, other_baseline, kind=JointEvidenceKind.CROSS_DEVICE_TRANSIENT
        )
        is EvidenceApplicability.NOT_APPLICABLE
    )
    assert (
        assess_joint_applicability(
            sw1, no_instant, kind=JointEvidenceKind.CROSS_DEVICE_TRANSIENT
        )
        is EvidenceApplicability.UNKNOWN
    )
    # 同一作用域不算跨设备瞬态。
    same_scope = _record(
        "e:s", subject="SW1", version_scope="device:SW1", state_epoch="BASE:1"
    )
    assert (
        assess_joint_applicability(
            sw1, same_scope, kind=JointEvidenceKind.CROSS_DEVICE_TRANSIENT
        )
        is EvidenceApplicability.NOT_APPLICABLE
    )


def test_D6_scenario_E_cross_time_historical() -> None:
    """D6（E）：跨时间历史组合必须在显式历史窗口内对齐；窗口外→NOT_APPLICABLE。"""
    evaluation = _context(
        target_time=TIME - timedelta(minutes=5), target_time_end=TIME + timedelta(minutes=5)
    )
    early = _record("e:early", observed_at=TIME - timedelta(minutes=1))
    late = _record("e:late", observed_at=TIME + timedelta(minutes=1))
    outside = _record("e:out", observed_at=TIME + timedelta(hours=2))
    assert (
        assess_joint_applicability(
            early, late, kind=JointEvidenceKind.CROSS_TIME_HISTORICAL, evaluation=evaluation
        )
        is EvidenceApplicability.APPLICABLE
    )
    assert (
        assess_joint_applicability(
            early, outside, kind=JointEvidenceKind.CROSS_TIME_HISTORICAL, evaluation=evaluation
        )
        is EvidenceApplicability.NOT_APPLICABLE
    )
    # 没有历史窗口就没有联合依据。
    assert (
        assess_joint_applicability(
            early, late, kind=JointEvidenceKind.CROSS_TIME_HISTORICAL
        )
        is EvidenceApplicability.UNKNOWN
    )


# ---------------------------------------------------------------------------
# E. 集合级 bundle 兼容性（整组共同基础，不做两两传推）
# ---------------------------------------------------------------------------


def test_E1_bundle_requires_a_global_common_instant() -> None:
    """E1：整组共同瞬间基础；`observed_at` 发散→UNKNOWN，不能靠两两配对放行。"""
    left = _record("e:1")
    same_time = _record("e:2", observed_at=TIME)
    another_time = _record("e:3", observed_at=TIME + timedelta(seconds=1))
    assert (
        assess_bundle_compatibility([left, same_time])
        is EvidenceApplicability.APPLICABLE
    )
    assert (
        assess_bundle_compatibility([left, another_time])
        is EvidenceApplicability.UNKNOWN
    )


def test_E2_bundle_detect_version_conflicts_across_the_whole_set() -> None:
    """E2：组内版本维度冲突→NOT_APPLICABLE；组内未知→UNKNOWN；空集→UNKNOWN。"""
    left = _record("e:1")
    conflict = _record("e:2", state_epoch="S2")
    assert (
        assess_bundle_compatibility([left, conflict])
        is EvidenceApplicability.NOT_APPLICABLE
    )
    unknown = _record("e:3", state_epoch=None)
    assert (
        assess_bundle_compatibility([left, unknown])
        is EvidenceApplicability.UNKNOWN
    )
    assert assess_bundle_compatibility([]) is EvidenceApplicability.UNKNOWN
    assert (
        assess_bundle_compatibility([left]) is EvidenceApplicability.APPLICABLE
    )


def test_E3_bundle_scenario_window_intersection() -> None:
    """E3：壳点条件用“所有查询窗口交集非空”作为整组共同瞬间。"""
    a = _record(
        "e:a",
        subject="A",
        version_scope="device:A",
        config_epoch="LAB:1",
        observed_at=TIME + timedelta(seconds=2),  # 位于自身窗口内
        collection_started_at=TIME,
        collection_ended_at=TIME + timedelta(seconds=5),
    )
    b_overlap = _record(
        "e:b",
        subject="B",
        version_scope="device:B",
        config_epoch="LAB:1",
        observed_at=TIME + timedelta(seconds=6),  # 位于自身窗口内
        collection_started_at=TIME + timedelta(seconds=2),
        collection_ended_at=TIME + timedelta(seconds=8),
    )
    disjoint = _record(
        "e:c",
        subject="C",
        version_scope="device:C",
        config_epoch="LAB:1",
        observed_at=TIME + timedelta(seconds=25),
        collection_started_at=TIME + timedelta(seconds=20),
        collection_ended_at=TIME + timedelta(seconds=30),
    )
    assert (
        assess_bundle_compatibility(
            [a, b_overlap], kind=JointEvidenceKind.CROSS_DEVICE_CONFIG
        )
        is EvidenceApplicability.APPLICABLE
    )
    assert (
        assess_bundle_compatibility(
            [a, disjoint], kind=JointEvidenceKind.CROSS_DEVICE_CONFIG
        )
        is EvidenceApplicability.UNKNOWN
    )


def test_E4_bundle_cross_device_config_and_transient() -> None:
    """E4：bundle 在跨设备场景下保持与两两判定一致的整体口径。"""
    sw1 = _record("e:sw1", subject="SW1", version_scope="device:SW1", config_epoch="LAB:1")
    sw2 = _record("e:sw2", subject="SW2", version_scope="device:SW2", config_epoch="LAB:1")
    sw3 = _record("e:sw3", subject="SW3", version_scope="device:SW3", config_epoch="LAB:1")
    assert (
        assess_bundle_compatibility(
            [sw1, sw2, sw3], kind=JointEvidenceKind.CROSS_DEVICE_CONFIG
        )
        is EvidenceApplicability.APPLICABLE
    )
    t1 = _record("e:t1", subject="SW1", version_scope="device:SW1", state_epoch="BASE:1")
    t2 = _record("e:t2", subject="SW2", version_scope="device:SW2", state_epoch="BASE:1")
    t3 = _record("e:t3", subject="SW3", version_scope="device:SW3", state_epoch="BASE:2")
    # 一个设备在另一基线下 → 整组瞬态联合失败（不是“多数通过”）。
    assert (
        assess_bundle_compatibility(
            [t1, t2, t3], kind=JointEvidenceKind.CROSS_DEVICE_TRANSIENT
        )
        is EvidenceApplicability.NOT_APPLICABLE
    )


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
