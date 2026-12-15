"""原始观测、采集范围和新鲜度。"""

from enum import StrEnum
from typing import Literal, Self

from pydantic import AwareDatetime, Field, model_validator

from anthill.contracts.base import StrictModel
from anthill.contracts.errors import ContractViolation
from anthill.network.reads import READ_CLI, ReadRequest


class ObservationStatus(StrEnum):
    """工具执行状态，与证据可用性分开记录。"""

    SUCCEEDED = "SUCCEEDED"
    """工具执行成功，正常产出采集输出。"""

    FAILED = "FAILED"
    """工具执行失败（发生系统、通信或运行时异常）。"""

    TIMED_OUT = "TIMED_OUT"
    """工具执行超时（超时属于工具执行异常，绝不代表“没有路由”）。"""

    PERMISSION_DENIED = "PERMISSION_DENIED"
    """权限不足或鉴权被拒（未授权绝不代表目标对象不存在）。"""

    UNSUPPORTED = "UNSUPPORTED"
    """目标设备或环境不支持该采集能力。"""


class ContextEpochs(StrictModel):
    """调用方关注的配置和运行状态版本。"""

    config_epoch: str | None = None
    state_epoch: str | None = None


class VersionAnchor(ContextEpochs):
    """观测时间窗口与版本锚点。未知版本不能当作通配符。"""

    observed_at: AwareDatetime
    collection_started_at: AwareDatetime | None = None
    collection_ended_at: AwareDatetime | None = None
    version_scope: str | None = None


OutputStream = Literal["stdout", "stderr"]
ArchiveStatus = Literal["AVAILABLE", "EPHEMERAL", "UNAVAILABLE", "FAILED"]


class RawOutputRef(StrictModel):
    stream: OutputStream
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    captured_bytes: int = Field(ge=0)
    capture_complete: bool | None = None
    truncated: bool = False

    @model_validator(mode="after")
    def check_capture(self) -> Self:
        if self.truncated and self.capture_complete is True:
            raise ValueError("truncated stream cannot be complete")
        return self


class ObservationRecord(StrictModel):
    """只读查询的执行结果。保留来源、采集窗口和归档状态，执行成功不保证解析或覆盖完整。"""

    observation_id: str = Field(min_length=1)
    acquisition_id: str | None = None
    request_id: str = Field(min_length=1)
    case_id: str = Field(min_length=1)
    device: str = Field(min_length=1)
    operation: str = Field(min_length=1)
    status: ObservationStatus
    collected_at: AwareDatetime
    collection_started_at: AwareDatetime | None = None
    collection_ended_at: AwareDatetime | None = None
    payload: dict = Field(default_factory=dict)
    error_code: str | None = None
    request: ReadRequest | None = None
    truncated: bool = False
    # Whether the adapter reached the device query transport, when supported.
    query_dispatched: bool | None = None
    exit_code: int | None = None
    raw_archive_status: ArchiveStatus | None = None
    raw_archive_error: str | None = None
    raw_output_refs: tuple[RawOutputRef, ...] = ()
    initiator: str | None = Field(default=None, min_length=1)
    executor: str | None = Field(default=None, min_length=1)
    task_ref: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def _collection_window_is_ordered(self) -> "ObservationRecord":
        """查询窗口（若给出）必须非空且起始不晚于结束。"""
        if (
            self.collection_started_at is not None
            and self.collection_ended_at is not None
            and self.collection_started_at > self.collection_ended_at
        ):
            raise ValueError("collection window must start at or before it ends")
        if (self.raw_archive_status in {"AVAILABLE", "EPHEMERAL"}) != bool(self.raw_output_refs):
            raise ValueError("available archive requires stream references")
        if len({ref.stream for ref in self.raw_output_refs}) != len(self.raw_output_refs):
            raise ValueError("raw output streams must be unique")
        return self

    @property
    def version(self) -> VersionAnchor:
        """Return the observation's collection instant and original epoch labels."""
        return VersionAnchor(
            observed_at=self.collected_at,
            collection_started_at=self.collection_started_at,
            collection_ended_at=self.collection_ended_at,
            version_scope=f"device:{self.device}",
            config_epoch=self.payload.get("config_epoch"),
            state_epoch=self.payload.get("state_epoch"),
        )

    @property
    def usable_stdout(self) -> bool:
        return (
            self.status == "SUCCEEDED"
            and self.exit_code in (None, 0)
            and self.raw_archive_status == "AVAILABLE"
            and not self.payload.get("query_warning")
            and any(raw.stream == "stdout" and raw.captured_bytes for raw in self.raw_output_refs)
            and self.payload.get("cli_status") not in {"COMMAND_ERROR", "EMPTY_OUTPUT"}
            and self.error_code in (None, "OUTPUT_TRUNCATED")
        )

    def matches_epochs(self, epochs) -> bool:
        return bool(
            epochs.config_epoch
            and epochs.state_epoch
            and self.payload.get("config_epoch") == epochs.config_epoch
            and self.payload.get("state_epoch") == epochs.state_epoch
        )

    def matches_request(self, request: ReadRequest) -> bool:
        """验证本观测记录是否与给定的查询请求在核心维度上严格匹配。"""
        return (
            self.request_id == request.request_id
            and self.case_id == request.case_id
            and self.device == request.device
            and self.operation == READ_CLI
            and self.payload.get("executed_command", request.command) == request.command
            and (self.request is None or self.request == request)
        )


class InMemoryObservationStore:
    r"""不可变、只增的内存观测记录存储库（L2 Observation Store）。

    保存所有通过 Gateway 执行的网络查询结果快照（包括成功、超时、拦截与异常失败记录），
    暂存本次读取，随后由 Host 提交到 Case 持久化存储。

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


# Classify recorded events only. These sets are not tool registrations.
OBSERVATION_READ_ACTIONS = frozenset({"read_observation"})
OBSERVATION_SEARCH_ACTIONS = frozenset({"search_observations"})
