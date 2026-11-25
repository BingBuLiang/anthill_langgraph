r"""观测记录存储（L2 Observation Store）。

`ObservationRecord` 的权威定义在 `anthill.contracts.observations`（契约层）。
本模块只保留内存存储实现，并继续导出该契约模型，使既有的
``from anthill.evidence.observations import ObservationRecord`` 导入路径保持可用。
"""

from anthill.contracts.errors import ContractViolation
from anthill.contracts.observations import ObservationRecord, observation_version_scope

__all__ = [
    "InMemoryObservationStore",
    "ObservationRecord",
    "observation_version_scope",
]


class InMemoryObservationStore:
    r"""不可变、只增的内存观测记录存储库（L2 Observation Store）。

    保存所有通过 Gateway 执行的网络查询结果快照（包括成功、超时、拦截与异常失败记录），
    为后续证据提取器（`ObservationInterpreter`）与全局审计提供唯一的物理数据源。

    **不变量与关键语义**

    1. **只增追加与单调性（Append-Only）**：
       观测记录一旦写入，绝不允许修改或删除。多次尝试追加相同内容视为幂等操作；
       若尝试使用相同 `observation_id` 写入不同内容，视为严重契约冲突并抛出 `ContractViolation`。
    2. **深拷贝快照隔离**：
       写入与读取均执行深拷贝（`model_copy(deep=True)`），防止外部组件就地篡改载荷。
    """

    def __init__(self) -> None:
        self._records: dict[str, ObservationRecord] = {}

    def append_once(self, record: ObservationRecord) -> None:
        r"""幂等地将一条观测记录写入存储库。

        Args:
            record: 待存储的观测记录实例。

        Raises:
            ContractViolation: 当存在同名 `observation_id` 但记录内容不一致时。
        """
        snapshot = record.model_copy(deep=True)
        previous = self._records.setdefault(record.observation_id, snapshot)
        if previous != snapshot:
            raise ContractViolation(f"conflicting observation ID: {record.observation_id}")

    def get(self, observation_id: str) -> ObservationRecord | None:
        r"""根据观测标识获取观测记录深拷贝副本。

        Args:
            observation_id: 观测唯一标识。

        Returns:
            匹配的 `ObservationRecord` 副本；若不存在则返回 `None`。
        """
        record = self._records.get(observation_id)
        return record.model_copy(deep=True) if record is not None else None

    def all_for_case(self, case_id: str) -> tuple[ObservationRecord, ...]:
        """Return all recorded outcomes for a Case in insertion order."""
        return tuple(
            record.model_copy(deep=True)
            for record in self._records.values()
            if record.case_id == case_id
        )
