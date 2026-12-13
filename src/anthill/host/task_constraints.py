"""Task restrictions may narrow Host permission and never increase it."""

from __future__ import annotations

from collections.abc import Iterable

from pydantic import model_validator

from anthill.contracts.base import StrictModel


class UserTaskConstraints(StrictModel):
    r"""用户提出的调查限制 $\hat\pi_u$；它是**候选**，不是授权。

    **语义**

    - 空集表示“用户没有额外要求”，不表示系统没有权限；
    - `requested_devices` 只能收窄调查，不能凭 Question 扩大读取范围；
    - `excluded_fault_targets` 与 `denied_read_devices` 是两个维度：
      排除故障归因不禁止读取，禁止读取也不自动排除故障可能。

    **不变量**

    \[
    \mathrm{requested\_devices}\cap\mathrm{denied\_read\_devices}=\varnothing.
    \]

    Attributes:
        requested_devices: 用户要求只关注哪些设备；只能收窄。
        denied_read_devices: 用户要求禁止读取的设备。
        excluded_fault_targets: 用户要求不得认定为故障根因的设备。
        denied_operations: 用户明确禁止的操作。
    """

    requested_devices: frozenset[str] = frozenset()
    denied_read_devices: frozenset[str] = frozenset()
    excluded_fault_targets: frozenset[str] = frozenset()
    denied_operations: frozenset[str] = frozenset()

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
