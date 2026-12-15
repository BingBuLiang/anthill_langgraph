"""Task restrictions may narrow Host permission and never increase it."""

from __future__ import annotations

from collections.abc import Iterable

from pydantic import Field, model_validator

from anthill.contracts.base import StrictModel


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


def _merge_cli_exclusions(
    current: UserTaskConstraints, devices: Iterable[str]
) -> UserTaskConstraints:
    r"""把命令行排除项并入已有的 $\hat\pi_u$（两个解释结果共用）。"""
    extra = frozenset(device.strip() for device in devices if device.strip())
    if not extra:
        return current
    return UserTaskConstraints(
        requested_devices=current.requested_devices,
        denied_read_devices=current.denied_read_devices,
        excluded_fault_targets=current.excluded_fault_targets | extra,
        denied_operations=current.denied_operations,
    )
