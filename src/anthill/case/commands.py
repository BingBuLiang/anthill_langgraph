"""启动诊断请求与已提交结果。"""

from typing import Literal

from pydantic import Field, JsonValue

from anthill.case.diagnosis import DiagnosisResult
from anthill.case.records import CaseStatus, OutputSpec
from anthill.contracts.base import StrictModel
from pydantic import BaseModel, SerializeAsAny


class StartDiagnosisCommand(StrictModel):
    """启动新 Case 的原始请求。指定读取设备只能收窄 Host 授权，排除故障目标仍可允许对照读取。"""

    case_id: str = Field(min_length=1)
    scenario_id: str = Field(min_length=1)
    question: str = Field(min_length=1)
    requested_read_devices: set[str] = Field(default_factory=set)
    excluded_fault_targets: set[str] = Field(default_factory=set)
    protocol_domains: frozenset[str] = Field(default_factory=frozenset)
    output_spec: OutputSpec | None = None


class CaseRunResult(StrictModel):
    """已提交的 Case 状态与结果。呈现错误不改变权威诊断记录。"""

    case_id: str = Field(min_length=1)
    status: CaseStatus
    diagnosis_ref: str | None = None
    rendered_answer: str | None = None
    diagnosis_result: DiagnosisResult | None = None
    diagnostic_decision: Literal["complete", "partial", "abstain"] | None = None
    presentation_error: str | None = None
    termination: dict[str, JsonValue] | None = None
    investigation_snapshot: dict[str, JsonValue] | None = None
    context_pack: SerializeAsAny[BaseModel] | None = None
    diagnosis_trace: tuple[dict[str, JsonValue], ...] = ()
