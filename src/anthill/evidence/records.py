from pydantic import AwareDatetime, Field, model_validator

from anthill.contracts.base import StrictModel
from anthill.evidence.status import (
    CoverageCompleteness,
    EvidenceOrigin,
    NegativeProofStatus,
    TargetTimeSemantics,
)


class VersionAnchor(StrictModel):
    """观测时间窗口与版本锚点。未知版本不能当作通配符。"""

    config_epoch: str | None = None
    state_epoch: str | None = None
    observed_at: AwareDatetime
    collection_started_at: AwareDatetime | None = None
    collection_ended_at: AwareDatetime | None = None
    version_scope: str | None = None

    @model_validator(mode="after")
    def _collection_window_is_ordered(self) -> "VersionAnchor":
        """查询窗口（若给出）必须非空且起始不晚于结束。"""
        if (
            self.collection_started_at is not None
            and self.collection_ended_at is not None
            and self.collection_started_at > self.collection_ended_at
        ):
            raise ValueError("collection window must start at or before it ends")
        return self


class EvaluationContext(StrictModel):
    """Time, epoch and evidence model constraints for applicability checks."""

    target_time: AwareDatetime | None = None
    target_time_end: AwareDatetime | None = None
    target_time_semantics: TargetTimeSemantics = TargetTimeSemantics.CURRENT
    config_epoch: str | None = None
    state_epoch: str | None = None
    semantic_model_version: str | None = Field(min_length=1)

    @model_validator(mode="after")
    def _target_window_is_ordered(self) -> "EvaluationContext":
        """同时给出目标窗口起止时，起点不能晚于终点。"""
        if (
            self.target_time is not None
            and self.target_time_end is not None
            and self.target_time > self.target_time_end
        ):
            raise ValueError("target window must start at or before it ends")
        return self


class Coverage(StrictModel):
    """观测覆盖范围与负向证明条件。仅完整覆盖的闭世界查询可在对应范围内支持缺失判断。"""

    domain: str = Field(min_length=1)  # e.g. CE/default/ipv4/loc_rib/exact-prefix
    completeness: CoverageCompleteness
    negative_proof: NegativeProofStatus

    def can_prove_absence(self, requested_domain: str) -> bool:
        """判断当前 Coverage 声明能否证明指定域内对象不存在。"""
        return (
            self.domain == requested_domain
            and self.completeness is CoverageCompleteness.COMPLETE
            and self.negative_proof is NegativeProofStatus.CLOSED_WORLD
        )


class ConfigPath(StrictModel):
    """配置片段在源观测中的位置。同源派生片段不能重复计作独立采样。"""

    blocks: tuple[str, ...]
    section: str = Field(min_length=1)
    view: str = Field(min_length=1)
    line_start: int = Field(ge=1)
    line_end: int = Field(ge=1)
    raw_line_start: int = Field(ge=1)
    raw_line_end: int = Field(ge=1)

    @model_validator(mode="after")
    def _line_ranges_are_consistent(self) -> "ConfigPath":
        if self.line_end < self.line_start or self.raw_line_end < self.raw_line_start:
            raise ValueError("ConfigPath line ranges must be non-empty")
        if self.raw_line_start - self.line_start != self.raw_line_end - self.line_end:
            raise ValueError("ConfigPath banner offset must be constant across the span")
        return self


class EvidenceRecord(StrictModel):
    """绑定观测来源、版本和覆盖的结构化证据。适用性由消费时的上下文决定。"""

    evidence_id: str = Field(min_length=1)
    observation_id: str = Field(min_length=1)
    case_id: str = Field(min_length=1)
    subject_key: str = Field(min_length=1)
    fact: dict = Field(default_factory=dict)
    coverage: Coverage
    version: VersionAnchor
    origin: EvidenceOrigin
    capability: str | None = Field(default=None, min_length=1)
    parser_version: str = Field(min_length=1)
    semantic_model_version: str | None = Field(default=None, min_length=1)
    source_span: ConfigPath | None = None
    source_config_digest: str | None = Field(
        default=None, pattern=r"^sha256:[0-9a-f]{64}$"
    )
    initiator: str | None = Field(default=None, min_length=1)
    executor: str | None = Field(default=None, min_length=1)
    task_ref: str | None = Field(default=None, min_length=1)
