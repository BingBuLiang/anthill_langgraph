"""Append-only evidence and validity history."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime
from threading import Lock

from pydantic import AwareDatetime, Field

from anthill.contracts.base import StrictModel
from anthill.contracts.errors import ContractViolation
from anthill.contracts.evidence import EvidenceRecord


class EvidenceInvalidation(StrictModel):
    r"""证据失效历史事件记录。

    设计文档 3.6 节规定：状态变化或配置更新时不粗暴删除旧证据，
    而是保留历史记录并追加失效原因与时间戳，以支持对故障当时状态的事后归因解释。

    Attributes:
        evidence_id: 被置为失效的证据标识。
        reason: 失效的具体技术或业务原因（如 `epoch changed`、`reconfigured`）。
        recorded_at: 失效事件记录的 UTC 时间戳。
    """

    evidence_id: str = Field(min_length=1)
    reason: str = Field(min_length=1)
    recorded_at: AwareDatetime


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

    4. **线程安全与数据隔离**：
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

    def mark_invalid(self, evidence_id: str, reason: str) -> EvidenceInvalidation:
        r"""记录证据失效事件。

        Args:
            evidence_id: 待失效的证据标识。
            reason: 明确的失效原因描述。

        Returns:
            创建的 `EvidenceInvalidation` 事件记录。

        Raises:
            KeyError: 当指定的证据 ID 不存在于账本中时。
        """
        with self._lock:
            if evidence_id not in self._records:
                raise KeyError(evidence_id)
            event = EvidenceInvalidation(
                evidence_id=evidence_id, reason=reason, recorded_at=datetime.now(UTC)
            )
            self._invalidations.setdefault(evidence_id, []).append(event)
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


def source_observation_ids(records: Iterable[EvidenceRecord]) -> frozenset[str]:
    r"""提取一组证据记录所关联的原始物理观测标识集合（谱系去重）。

    **核心设计目标（Section 3.5, INV-10）**：
    同一 ObservationRecord 可能提取出多个 EvidenceRecord，甚至支撑多个 Finding。
    诊断引擎在进行交叉验证评估时，必须通过源观测 ID 判断事实是否来自同一物理采样，
    防止将来自同一底层回显的多条派生记录误判为多次独立的物理印证。

    Args:
        records: 证据记录可迭代集合。

    Returns:
        包含的所有不重复源 `observation_id` 冻结集合。
    """
    return frozenset(record.observation_id for record in records)
