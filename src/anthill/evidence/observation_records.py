"""原始观测、采集范围和新鲜度。"""

from datetime import datetime, timedelta
from typing import Literal, Self

from pydantic import AwareDatetime, Field, model_validator

from anthill.contracts.base import StrictModel
from anthill.evidence.status import ObservationStatus
from anthill.network.reads import ReadRequest

OutputStream = Literal["stdout", "stderr"]
ArchiveStatus = Literal["AVAILABLE", "EPHEMERAL", "UNAVAILABLE", "FAILED"]
NormalizationStatus = Literal["READY", "PARTIAL", "UNSUPPORTED", "FAILED", "NOT_ATTEMPTED"]
DYNAMIC_OBSERVATION_MAX_AGE = timedelta(minutes=10)


def observation_fresh(row: "ObservationRecord", now: datetime) -> bool:
    """Age policy only. Callers still check current epochs, permissions and invalidations."""
    if row.payload.get("source") == "CTBENCH_STATIC_REPLAY":
        return True
    return now - DYNAMIC_OBSERVATION_MAX_AGE <= row.collected_at <= now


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
    normalization_status: NormalizationStatus | None = None
    normalization_error: str | None = None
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
        if self.normalization_status == "PARTIAL" and not self.truncated:
            raise ValueError("partial salvage requires capture truncation")
        return self

    @property
    def has_partial_normalization(self) -> bool:
        return (
            self.truncated and self.normalization_status == "PARTIAL"
            and self.status in {ObservationStatus.SUCCEEDED, ObservationStatus.FAILED}
            and self.error_code in {None, "OUTPUT_TRUNCATED"}
        )

    def matches_request(self, request: ReadRequest) -> bool:
        """验证本观测记录是否与给定的查询请求在核心维度上严格匹配。"""
        return (
            self.request_id == request.request_id
            and self.case_id == request.case_id
            and self.device == request.device
            and self.operation == request.operation
            and (self.request is None or self.request == request)
        )


def observation_version_scope(observation: ObservationRecord) -> str | None:
    """按来源设备确定观测的版本作用域。"""
    device = (observation.device or "").strip()
    if not device:
        return None
    return f"device:{device}"


__all__ = ["ObservationRecord", "observation_version_scope"]
