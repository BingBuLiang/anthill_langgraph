"""Case 任务、授权上界和生命周期记录。"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from enum import StrEnum
from typing import Self

from pydantic import Field, model_validator

from anthill.case.result import DiagnosisResult
from anthill.contracts.base import Ref, StrictModel
from anthill.contracts.errors import PermissionDenied
from anthill.evidence.observations import ContextEpochs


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
    """执行已停止，Host 可交付已保存且有效的部分诊断。"""

    FAILED = "FAILED"
    """任务执行异常失败（非假设证伪；Case `FAILED` 不意味着任何假设为 FALSE）。"""


class Symptom(StrictModel):
    """User-reported behavior. Hints grant no access and establish no facts."""

    symptom_id: Ref
    description: str = Field(
        min_length=1,
        description="Reported behavior in the original problem.",
    )
    source_quote: Ref | None = Field(default=None, exclude_if=lambda value: value is None)
    object_hints: tuple[Ref, ...] = Field(
        (), description="Objects named in connection with this symptom.",
    )

    @model_validator(mode="after")
    def unique_hints(self) -> Self:
        if len(set(self.object_hints)) != len(self.object_hints):
            raise ValueError("object_hints must be unique")
        return self


class DiagnosisGoal(StrictModel):
    """需要解释的用户症状。"""

    symptoms: tuple[Symptom, ...] = Field(min_length=1)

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
    ) -> DiagnosisGoal:
        """构造只含一个报告症状的目标（离线回放与测试的便捷入口）。"""
        return cls(
            symptoms=(
                Symptom(
                    symptom_id=symptom_id,
                    description=description,
                    object_hints=tuple(object_hints),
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
    adapter_options: dict[str, tuple[Ref, ...]] = Field(default_factory=dict, description="Frozen output adapter constraints by field.")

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

    diagnostic_conditions: tuple[str, ...] = Field(default=(), exclude_if=lambda v: not v)
    scope_seeds: tuple[str, ...] = ()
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


def current_epochs(tx, case_id):
    for event in reversed(tx.diagnosis_events(case_id)):
        if event["kind"] in {"initialized", "runtime_epochs"}:
            return ContextEpochs(
                config_epoch=event.get("config_epoch"), state_epoch=event.get("state_epoch")
            )
    return ContextEpochs()


class UserTaskConstraints(StrictModel):
    """Operator restrictions can only narrow access. Reading and fault attribution are independent."""

    requested_devices: frozenset[str] = Field(
        frozenset(), description="Limit reads to these devices. Exclude any denied devices.",
    )
    denied_read_devices: frozenset[str] = Field(
        frozenset(), description="Devices the operator prohibits reading.",
    )
    excluded_fault_targets: frozenset[str] = Field(
        frozenset(), description="Devices excluded from fault attribution.",
    )
    denied_operations: frozenset[str] = Field(
        frozenset(), description="Operations prohibited by the operator.",
    )

    @model_validator(mode="after")
    def no_self_contradiction(self) -> UserTaskConstraints:
        if self.requested_devices & self.denied_read_devices:
            raise ValueError("requested_devices overlaps denied_read_devices")
        return self
