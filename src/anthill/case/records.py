"""Case 任务、授权上界和生命周期记录。"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import Field, StringConstraints, model_validator

from anthill.case.diagnosis import DiagnosisResult
from anthill.contracts.base import Ref, StrictModel
from anthill.contracts.errors import PermissionDenied


class CaseStatus(StrEnum):
    """Case 生命周期状态。执行失败不能证伪假设。"""

    CREATED = "CREATED"
    """任务已创建但尚未开始执行调度。"""

    RUNNING = "RUNNING"
    """任务正在运行/诊断执行中。"""

    COMPLETED = "COMPLETED"
    """任务已正常执行完毕并产生诊断结论。"""

    ABSTAINED = "ABSTAINED"
    """任务已正式主动弃权。"""

    STOPPED = "STOPPED"
    """执行已停止，未提交正式诊断响应。"""

    FAILED = "FAILED"
    """任务执行异常失败（非假设证伪；Case `FAILED` 不意味着任何假设为 FALSE）。"""


class SymptomType(StrEnum):
    """症状的语义标签；只描述“观察到什么异常”，不描述“为什么”。"""

    UNCLASSIFIED = "UNCLASSIFIED"
    REACHABILITY_FAILURE = "REACHABILITY_FAILURE"
    ROUTE_ABSENCE = "ROUTE_ABSENCE"
    NEIGHBORSHIP_FAILURE = "NEIGHBORSHIP_FAILURE"
    VRRP_DUAL_MASTER = "VRRP_DUAL_MASTER"
    INTERFACE_DOWN = "INTERFACE_DOWN"


class SymptomDescription(StrictModel):
    """Reported symptom and optional localization hints."""

    description: Annotated[str, StringConstraints(min_length=1, max_length=2000)] = Field(
        description="Reported behavior in the original problem.",
    )
    object_hints: tuple[Ref, ...] = Field(
        (), description="Objects named in connection with this symptom.",
    )
    symptom_type: SymptomType = Field(
        SymptomType.UNCLASSIFIED, description="Observed symptom category, if known.",
    )

    @model_validator(mode="after")
    def unique_hints(self) -> Self:
        if len(set(self.object_hints)) != len(self.object_hints):
            raise ValueError("object_hints must be unique")
        return self


class ReportedSymptom(SymptomDescription):
    symptom_id: Ref
    source: Literal["USER_REPORTED"] = "USER_REPORTED"


class DiagnosisGoal(StrictModel):
    """需要解释的症状和诊断粒度。"""

    symptoms: tuple[ReportedSymptom, ...] = Field(min_length=1)
    objective: Literal["ROOT_CAUSE_ANALYSIS"] = "ROOT_CAUSE_ANALYSIS"
    target_granularity: Literal["CONFIGURATION_LEVEL"] = "CONFIGURATION_LEVEL"

    @model_validator(mode="after")
    def unique_symptom_ids(self) -> Self:
        ids = [symptom.symptom_id for symptom in self.symptoms]
        if len(set(ids)) != len(ids):
            raise ValueError("symptom_id must be unique inside a goal")
        return self

    @classmethod
    def single_symptom(
        cls,
        description: str,
        *,
        object_hints: Sequence[str] = (),
        symptom_id: str = "symptom-1",
        symptom_type: SymptomType = SymptomType.UNCLASSIFIED,
    ) -> DiagnosisGoal:
        """构造只含一个报告症状的目标（解释器与测试的便捷入口）。"""
        return cls(
            symptoms=(
                ReportedSymptom(
                    symptom_id=symptom_id,
                    description=description,
                    object_hints=tuple(object_hints),
                    symptom_type=symptom_type,
                ),
            )
        )


class OutputSpec(StrictModel):
    """用户要求的结果呈现格式，不改变诊断粒度或证据要求。"""

    format: Ref = Field(description="Requested presentation format.")
    fields: tuple[Ref, ...] = Field(min_length=1, description="Required output fields in order.")
    delimiter: Ref | None = Field(None, description="Requested field separator.")
    allowed_fault_reasons: tuple[Ref, ...] = Field((), description="Allowed fault categories.")
    one_fault_per_line: bool = Field(False, description="Whether each fault needs its own line.")
    formatting_constraints: tuple[Ref, ...] = Field(
        (), description="Additional explicit formatting instructions.",
    )
    alternate_field_sets: tuple[tuple[Ref, ...], ...] = Field(
        (), description="Alternative permitted field sequences.",
    )
    fault_reasons_by_locator: dict[Literal["destination-IP", "fault-port"], tuple[Ref, ...]] = Field(
        default_factory=dict,
        description="When supplied by a scoring adapter, complete requires a listed reason and its matching locator.",
    )

    @model_validator(mode="after")
    def unique_fields(self) -> Self:
        if len(set(self.fields)) != len(self.fields):
            raise ValueError("fields must be unique")
        if len(set(self.allowed_fault_reasons)) != len(self.allowed_fault_reasons):
            raise ValueError("allowed_fault_reasons must be unique")
        if len(set(self.formatting_constraints)) != len(self.formatting_constraints):
            raise ValueError("formatting_constraints must be unique")
        seen = {self.fields}
        for field_set in self.alternate_field_sets:
            if not field_set:
                raise ValueError("alternate field sets must be nonempty")
            if len(set(field_set)) != len(field_set):
                raise ValueError("alternate field sets must not repeat a field")
            if field_set in seen:
                raise ValueError("alternate field sets must differ from the primary fields")
            seen.add(field_set)
        return self


class ReportedContextKind(StrEnum):
    """用户报告上下文的类别；类别只描述“用户说了什么”，不描述可信度。"""

    TOPOLOGY_HINT = "TOPOLOGY_HINT"
    """用户描述的连接关系，例如“CE、ISP、ORIGIN 依次连接”。"""

    OBJECT_HINT = "OBJECT_HINT"
    """用户提到的对象线索，例如接口名、地址、协议实例。"""

    INTENT_ASSUMPTION = "INTENT_ASSUMPTION"
    """用户报告的设计意图，例如“不计划部署 NAT”。"""

    ROOT_CAUSE_HINT = "ROOT_CAUSE_HINT"
    """用户提出的可能原因；只是线索，不是已验证假设。"""

    ENVIRONMENT_DESCRIPTION = "ENVIRONMENT_DESCRIPTION"
    """用户对运行环境的描述，例如主机类型、平台限制。"""


class ContextStatement(StrictModel):
    """Reported context with the original wording."""

    kind: ReportedContextKind = Field(description="Type of reported context.")
    statement: Annotated[str, StringConstraints(min_length=1, max_length=2000)] = Field(
        description="Reported background fact or assertion.",
    )
    source_text: Annotated[str, StringConstraints(min_length=1, max_length=2000)] = Field(
        description="Exact supporting words from the question.",
    )


class ReportedContextItem(ContextStatement):
    source: Literal["USER_REPORT"] = "USER_REPORT"


class TaskContract(StrictModel):
    """初始化时冻结任务、授权上界与排除项。任务线索不授予或收窄设备权限。"""

    question: str = Field(min_length=1)
    goal: DiagnosisGoal

    readable_devices: frozenset[str] = Field(min_length=1)
    denied_read_devices: frozenset[str] = frozenset()
    excluded_fault_targets: frozenset[str] = frozenset()
    allowed_operations: frozenset[str] = frozenset()
    denied_operations: frozenset[str] = frozenset()
    allowed_config_sections: frozenset[str] = frozenset()
    denied_config_sections: frozenset[str] = frozenset()

    output_spec: OutputSpec | None = None
    reported_context: tuple[ReportedContextItem, ...] = ()

    scope_seeds: tuple[str, ...] = ()
    protocol_domains: frozenset[str] = frozenset()
    revision: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def check_authority(self) -> TaskContract:
        if self.readable_devices & self.denied_read_devices:
            raise ValueError("readable_devices overlaps denied_read_devices")
        if self.allowed_operations & self.denied_operations:
            raise ValueError("allowed_operations overlaps denied_operations")
        if self.allowed_config_sections & self.denied_config_sections:
            raise ValueError("allowed_config_sections overlaps denied_config_sections")
        if any(
            not device.strip()
            for device in (
                self.readable_devices | self.denied_read_devices | self.excluded_fault_targets
            )
        ):
            raise ValueError("device identifiers must not be blank")
        if len(set(self.scope_seeds)) != len(self.scope_seeds) or any(
            not seed.strip() for seed in self.scope_seeds
        ):
            raise ValueError("scope_seeds must be unique nonempty hints")
        return self

    def can_read(self, device: str) -> bool:
        r"""读取许可判定 $\operatorname{CanRead}(d,K)$；仍需查询级授权与范围约束。"""
        return device in self.readable_devices and device not in self.denied_read_devices

    @property
    def allowed_fault_targets(self) -> frozenset[str]:
        return self.readable_devices - self.excluded_fault_targets

    def require_fault_targets(self, devices: Iterable[str]) -> None:
        for device in devices:
            if not self.allows_fault_target(device):
                raise PermissionDenied(f"EXCLUDED_FAULT_TARGET: {device}")

    def allows_fault_target(self, device: str) -> bool:
        r"""故障归因资格：$\operatorname{FaultTargetAllowed}(d,K)$。"""
        return device in self.allowed_fault_targets


class CaseRecord(StrictModel):
    """Case 身份、冻结任务和提交修订号。生命周期事务负责检查状态转移、递增修订和终态保护。"""

    case_id: str = Field(min_length=1)
    status: CaseStatus = CaseStatus.CREATED
    task: TaskContract
    revision: int = Field(default=0, ge=0)
    diagnosis_result: DiagnosisResult | None = None

    def advance(
        self, status: CaseStatus, *, result: DiagnosisResult | None = None
    ) -> Self:
        return self.model_copy(update={
            "status": status, "revision": self.revision + 1, "diagnosis_result": result,
        })
