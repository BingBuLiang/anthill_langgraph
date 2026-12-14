"""Append-only evidence and validity history."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from enum import StrEnum
from threading import Lock

from pydantic import AwareDatetime, Field

from anthill.contracts.base import StrictModel
from anthill.evidence.capture import (
    complete_stdout_digest, configuration_capture, configuration_capture_complete,
)
from anthill.evidence.status import EvidenceOrigin
from anthill.contracts.errors import ContractViolation
from anthill.evidence.records import EvidenceRecord, VersionAnchor
from anthill.evidence.observation_records import ObservationRecord
from anthill.network.frr import READ_DEVICE_CONFIG
from anthill.network.raw_outputs import RawOutputError


class InvalidationKind(StrEnum):
    r"""证据失效事件的三类根因（P1-5）。

    | 类 | 含义 | 是否进账本 |
    | --- | --- | --- |
    | `RELIABILITY` | 证据本身不可靠（来源/解析可溯性缺陷等） | 是 |
    | `SUPERSEDED` | 被更新的版本取代，不再代表当前状态；历史仍可复用 | 是 |
    | `CONTEXT_MISMATCH` | 仅对别的上下文不适用（时间/Epoch 不契合） | **否**（适用性判据职责） |
    """

    RELIABILITY = "reliability"
    SUPERSEDED = "superseded"
    CONTEXT_MISMATCH = "context-mismatch"


class EvidenceInvalidation(StrictModel):
    r"""证据失效历史事件记录。

    设计文档 3.6 节规定：状态变化或配置更新时不粗暴删除旧证据，
    而是保留历史记录并追加失效原因与时间戳，以支持对故障当时状态的事后归因解释。

    **只增不改**：`recorded_at` 一经写入不再变化；同一证据可以有多条失效事件
    （例如先因版本更新被 `SUPERSEDED`，后因来源存疑被标注 `RELIABILITY`）。

    Attributes:
        evidence_id: 被置为失效的证据标识。
        kind: 失效类别（`InvalidationKind`）；默认 `SUPERSEDED`。
        reason: 失效的具体技术或业务原因（如 `epoch changed`、`reconfigured`）。
        recorded_at: 失效事件记录的 UTC 时间戳。
        source: 录入此失效事件的触发来源（如 `discovery:observation:<id>`）。
        scope: 失效声明适用的范围（一般为该证据的 `subject_key`）；
            `None` 表示不限定。
        effective_at: 该失效从何时生效；`None` 表示记录时刻即生效。
        old_version: 被取代前的版本锚点快照；`None` 表示未记录。
        new_version: 取代它的新版本锚点快照；`None` 表示未记录或无新版本。
        related_observation_id: 触发该失效的观测标识（如探测到版本变化的读取）。
        superseded_by: 取代该证据的新 `evidence_id`；`None` 表示不是被单一新证据取代。
    """

    evidence_id: str = Field(min_length=1)
    reason: str = Field(min_length=1)
    recorded_at: AwareDatetime
    kind: InvalidationKind = InvalidationKind.SUPERSEDED
    source: str | None = Field(default=None, min_length=1)
    scope: str | None = None
    effective_at: AwareDatetime | None = None
    old_version: VersionAnchor | None = None
    new_version: VersionAnchor | None = None
    related_observation_id: str | None = Field(default=None, min_length=1)
    superseded_by: str | None = Field(default=None, min_length=1)


class InMemoryEvidenceLedger:
    r"""不可变、只增的内存权威证据账本（L2 Evidence Ledger，$\mathcal E_t$ 载体）。

    维护 Case 执行过程中所产生的所有可用与历史 `EvidenceRecord` 集合。

    **不变量与关键原则（Section 3.6）**

    1. **只增追加，历史不删除（Append-Only）**：
       网络证据一旦存入账本，任何后续操作（如配置重新下发、状态变迁）
       均不得将其从物理存储中删除。历史证据可能仍是解释故障发生时刻（Root Cause Origin）的关键材料。

    2. **显式失效与原因留痕**：
       当证据被后续事件或更高版本 Epoch 声明过期时，通过 `mark_invalid` 记录失效事件。
       默认查询（`find`）仅返回当前未失效的有效证据，
       但允许通过 `include_invalid=True` 审计全量历史。

    3. **身份唯一与幂等性保障**：
       同一 `evidence_id` 重复写入相同内容被视为幂等操作；
       尝试对同一 `evidence_id` 写入不同内容将抛出 `ContractViolation`。
       失效事件同样幂等：同一逻辑事件（`kind` + `superseded_by`/`reason`）不会被重复追加。

    4. **失效 ≠ 删除 ≠ 妄判**：
       - 失效只关闭“当前状态”的默认可见性，历史检索（`include_invalid=True`）
         仍然完整保留；
       - 只有**经确认的变化**（如配置 `source_config_digest` 差异、`state_epoch`
         明确变化）才应触发 `SUPERSEDED`；单一 `EvaluationContext` 不匹配不属于
         失效事件（那是 `assess_applicability` 的职责，`CONTEXT_MISMATCH` 不进账本）。

    5. **线程安全与数据隔离**：
       所有写入与检索操作均受互斥锁保护，进出账本的数据均做深拷贝隔离。
    """

    def __init__(self) -> None:
        self._records: dict[str, EvidenceRecord] = {}
        self._invalidations: dict[str, list[EvidenceInvalidation]] = {}
        self._lock = Lock()

    def fork(self) -> InMemoryEvidenceLedger:
        """Stage additions against a snapshot of the records and validity history."""
        staged = InMemoryEvidenceLedger()
        with self._lock:
            # Records and events are replaced at the boundary, and readers get copies.
            staged._records = self._records.copy()
            staged._invalidations = {
                key: events.copy() for key, events in self._invalidations.items()
            }
        return staged

    def append_once(self, record: EvidenceRecord) -> None:
        r"""幂等地将一条证据记录追加至账本。

        Args:
            record: 待收录的 `EvidenceRecord`。

        Raises:
            ContractViolation: 尝试对已存在的证据 ID 写入不同内容时。
        """
        snapshot = record.model_copy(deep=True)
        with self._lock:
            previous = self._records.setdefault(record.evidence_id, snapshot)
            if previous != snapshot:
                raise ContractViolation(f"conflicting evidence ID: {record.evidence_id}")

    def get(self, evidence_id: str) -> EvidenceRecord | None:
        r"""根据证据标识读取单条历史记录（包含已失效证据）。

        Args:
            evidence_id: 证据唯一标识。

        Returns:
            证据记录深拷贝副本；不存在则返回 `None`。
        """
        with self._lock:
            record = self._records.get(evidence_id)
        return record.model_copy(deep=True) if record is not None else None

    def find(
        self, case_id: str, subject_key: str, *, include_invalid: bool = False
    ) -> tuple[EvidenceRecord, ...]:
        r"""检索特定 Case 与主体键下的证据记录列表。

        Args:
            case_id: 所属 Case 标识。
            subject_key: 规范化主体作用域键。
            include_invalid: 是否包含已被标记为失效的历史证据，默认为 `False`。

        Returns:
            满足条件的证据记录元组深拷贝。
        """
        with self._lock:
            matches = tuple(
                record
                for record in self._records.values()
                if record.case_id == case_id
                and record.subject_key == subject_key
                and (include_invalid or record.evidence_id not in self._invalidations)
            )
        return tuple(record.model_copy(deep=True) for record in matches)

    def active_for_case(self, case_id: str) -> tuple[EvidenceRecord, ...]:
        """Return a snapshot of active evidence for admission within one Case."""
        with self._lock:
            return tuple(
                record.model_copy(deep=True)
                for key, record in self._records.items()
                if record.case_id == case_id and key not in self._invalidations
            )

    def all_for_case(self, case_id: str) -> tuple[EvidenceRecord, ...]:
        """Return all evidence for a Case, including its invalidated records."""
        with self._lock:
            return tuple(
                record.model_copy(deep=True)
                for record in self._records.values()
                if record.case_id == case_id
            )

    def mark_invalid(
        self, evidence_id: str, reason: str, **overrides: object
    ) -> EvidenceInvalidation:
        r"""记录证据失效事件（幂等）。

        2 参数形式（`evidence_id, reason`）保持历史兼容；更丰富的失效信息通过
        关键字参数传给 `EvidenceInvalidation`（如 `kind`、`source`、`scope`、
        `effective_at`、`old_version`、`new_version`、`related_observation_id`、
        `superseded_by`）。同一逻辑失效事件（`kind` + `reason` +
        `superseded_by`/`related_observation_id`）不会被重复追加。

        Args:
            evidence_id: 待失效的证据标识。
            reason: 明确的失效原因描述。
            **overrides: 额外的 `EvidenceInvalidation` 字段。

        Returns:
            创建的 `EvidenceInvalidation` 事件记录；若该逻辑事件已存在则返回既有事件。

        Raises:
            KeyError: 当指定的证据 ID 不存在于账本中时。
        """
        event = EvidenceInvalidation(
            evidence_id=evidence_id,
            reason=reason,
            recorded_at=datetime.now(UTC),
            **overrides,  # type: ignore[arg-type]
        )
        return self.record_invalidation(event)

    def record_invalidation(self, event: EvidenceInvalidation) -> EvidenceInvalidation:
        r"""幂等地记录一条已构造的失效事件（用于从持久化/提交结果回放）。

        比较一个“逻辑键”来去重：同一证据下，若已有相同 `kind` 且相同
        `superseded_by`（为空时用 `reason`）的事件，则不重复追加。

        Args:
            event: 待记录的 `EvidenceInvalidation`。

        Returns:
            `event` 本身；若逻辑重复则返回账本中已存在的对应事件。

        Raises:
            KeyError: 当事件引用的证据 ID 不存在于账本中时。
        """
        with self._lock:
            if event.evidence_id not in self._records:
                raise KeyError(event.evidence_id)
            prior = self._invalidations.get(event.evidence_id, ())
            for existing in prior:
                if _same_invalidation(existing, event):
                    return existing
            events = self._invalidations.setdefault(event.evidence_id, [])
            events.append(event.model_copy(deep=True))
        return event

    def invalidations(self, evidence_id: str) -> tuple[EvidenceInvalidation, ...]:
        r"""查询指定证据的所有历史失效事件。

        Args:
            evidence_id: 证据标识。

        Returns:
            该证据关联的所有失效事件元组。
        """
        with self._lock:
            return tuple(self._invalidations.get(evidence_id, ()))


def _same_invalidation(
    first: EvidenceInvalidation, second: EvidenceInvalidation
) -> bool:
    """两个失效事件是否描述同一个逻辑失效（幂等去重的键）。"""
    if first.evidence_id != second.evidence_id or first.kind is not second.kind:
        return False
    if first.superseded_by is not None or second.superseded_by is not None:
        return first.superseded_by == second.superseded_by
    return first.reason == second.reason


def supersede_stale_evidence(
    ledger: InMemoryEvidenceLedger,
    *,
    case_id: str,
    new_records: Iterable[EvidenceRecord],
    source: str | None = None,
    recorded_at: AwareDatetime | None = None,
    observation: ObservationRecord | None = None,
    read_capture: Callable[[str, int], bytes] | None = None,
) -> tuple[EvidenceInvalidation, ...]:
    r"""对已提交的新证据做“被取代而不再代表当前状态”的失效判定（P1-5 生产触发）。

    成功且完整的新配置观测接替同设备、同 section 和视图的旧配置记录。
    只使用采集范围、版本和经过验证的完整归档；旧来源只退出当前复用，历史照常保留。

    未传入配置观测时，沿用逐主体的版本比较：

    - 配置证据（`source_config_digest` 非空）：同主体、同能力、同来源方式下，
      旧证据的 digest 非空且**与新 digest 不同** → 旧证据被新证据取代；
    - 状态证据（同一能力/来源的 `OBSERVED_STATE`）：旧 `state_epoch` 非空且与新的
      **不同** → 旧状态证据被取代。

    边界是硬性的：

    - **不做通配**：任一 digest/epoch 为 `None` 时不发事件（无法确认变化）；
    - **不做联动**：单次 `EvaluationContext` 不匹配、修改其他主体/别的证据种类，
      都不在这里触发失效——失效只作用于本次新证据命中的主体与能力；
    - **不删历史**：只追加失效事件，记录永远保留。
    - 已失效记录不再重复标记（`mark_invalid` 幂等）。

    Args:
        ledger: 证据账本；新记录须已 `append_once`，失效事件也会写回账本。
        case_id: 所属 Case。
        new_records: 本次提交产生的新证据记录。
        source: 失效事件来源说明（如 `observation:<id>`）。
        recorded_at: 统一的事件时间戳；默认取当前 UTC。

    Returns:
        本次新产生的失效事件元组（常为空——绝大多数读取不构成版本变化）。
    """
    if observation is not None and observation.operation == READ_DEVICE_CONFIG:
        capture = configuration_capture(observation)
        digest = complete_stdout_digest(observation)
        epoch = observation.payload.get("config_epoch")
        if (
            observation.case_id != case_id or observation.error_code is not None
            or observation.payload.get("cli_status") in {"COMMAND_ERROR", "EMPTY_OUTPUT"}
            or not isinstance(epoch, str) or not epoch.strip()
            or capture is None or digest is None or read_capture is None
        ):
            return ()
        stdout = next(ref for ref in observation.raw_output_refs if ref.stream == "stdout")
        if stdout.truncated:
            return ()
        restriction, terminator = capture
        section, view = ("all", "integrated-vtysh") if restriction is None else ("bgp", "bgpd")
        device = observation.device.strip().upper()
        superseded = tuple(
            old for old in ledger.active_for_case(case_id)
            if old.capability == READ_DEVICE_CONFIG
            and old.origin is EvidenceOrigin.EXPLICIT_CONFIG
            and old.fact.get("device") == device
            and old.source_span is not None
            and old.source_span.view == view
            and old.source_span.section == section
            and old.version.observed_at < observation.collected_at
        )
        if not superseded:
            return ()
        try:
            data = read_capture(digest, stdout.captured_bytes)
        except RawOutputError:
            return ()
        if not configuration_capture_complete(data, terminator):
            return ()
        return tuple(
            ledger.mark_invalid(
                old.evidence_id,
                "superseded by a newer complete read of the same configuration view",
                kind=InvalidationKind.SUPERSEDED,
                source=source,
                scope=old.subject_key,
                effective_at=observation.collected_at,
                old_version=old.version,
                related_observation_id=observation.observation_id,
            )
            for old in superseded
        )
    now = recorded_at or datetime.now(UTC)
    events: list[EvidenceInvalidation] = []
    for new_record in new_records:
        active = [
            record
            for record in ledger.find(case_id, new_record.subject_key)
            if record.evidence_id != new_record.evidence_id
            and record.capability == new_record.capability
            and record.origin == new_record.origin
        ]
        for old in active:
            if not _confirmed_supersession(old, new_record):
                continue
            event = ledger.mark_invalid(
                old.evidence_id,
                "superseded by a confirmed version change",
                kind=InvalidationKind.SUPERSEDED,
                source=source,
                scope=new_record.subject_key,
                effective_at=now,
                old_version=old.version.model_copy(deep=True),
                new_version=new_record.version.model_copy(deep=True),
                related_observation_id=new_record.observation_id,
                superseded_by=new_record.evidence_id,
            )
            events.append(event)
    return tuple(events)


def _confirmed_supersession(old: EvidenceRecord, new: EvidenceRecord) -> bool:
    """旧证据是否被同主体的新证据**确认**取代（只在明确差异时返回 True）。"""
    if old.origin is not new.origin or old.capability != new.capability:
        return False
    old_digest = old.source_config_digest
    new_digest = new.source_config_digest
    if old_digest is not None and new_digest is not None:
        return old_digest != new_digest
    old_state = old.version.state_epoch
    new_state = new.version.state_epoch
    if old_state is not None and new_state is not None:
        return old_state != new_state
    return False


def source_observation_ids(records: Iterable[EvidenceRecord]) -> frozenset[str]:
    r"""提取一组证据记录所关联的原始物理观测标识集合（谱系去重）。

    **核心设计目标（Section 3.5, INV-10）**：
    同一 ObservationRecord 可能提取出多个 EvidenceRecord。
    诊断引擎在进行交叉验证评估时，必须通过源观测 ID 判断事实是否来自同一物理采样，
    防止将来自同一底层回显的多条派生记录误判为多次独立的物理印证。

    Args:
        records: 证据记录可迭代集合。

    Returns:
        包含的所有不重复源 `observation_id` 冻结集合。
    """
    return frozenset(record.observation_id for record in records)
