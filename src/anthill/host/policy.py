"""Narrow the Host CLI grant by deployed devices and explicit user restrictions."""

from __future__ import annotations

from collections.abc import Collection, Iterable

from pydantic import Field, model_validator

from anthill.contracts.base import StrictModel
from anthill.contracts.errors import PermissionDenied
from anthill.host.task_constraints import UserTaskConstraints
from anthill.network.reads import READ_CLI


def _normalize(devices: Iterable[str]) -> frozenset[str]:
    return frozenset(device.strip().upper() for device in devices if device.strip())


def _normalize_operations(operations: Iterable[str]) -> frozenset[str]:
    """操作标识只去空白，不做大小写归一：它必须与能力注册表的键逐字一致。"""
    return frozenset(operation.strip() for operation in operations if operation.strip())


class HostPolicy(StrictModel):
    r"""可信 Host 侧的授权基线 $\pi_{\mathrm{host}}$。

    **不变量**

    \[
    R_{\mathrm{host}}\cap D^{\mathrm{host}}_{\mathrm{read}}=\varnothing,
    \qquad
    O_{\mathrm{host}}\cap O^{\mathrm{host}}_{\mathrm{deny}}=\varnothing.
    \]

    Attributes:
        readable_devices: Host 允许读取的设备；仍需与部署清单求交。
        denied_read_devices: Host 明确禁止读取的设备。
        allowed_operations: Host 允许的只读能力；当前只支持 READ_CLI。
        denied_operations: Host 明确禁止的操作。
        excluded_fault_targets: Host 层面不允许作为故障归因的设备。
    """

    readable_devices: frozenset[str]
    denied_read_devices: frozenset[str] = frozenset()
    allowed_operations: frozenset[str]
    denied_operations: frozenset[str] = frozenset()
    excluded_fault_targets: frozenset[str] = frozenset()
    allowed_config_sections: frozenset[str] = frozenset()

    @model_validator(mode="after")
    def no_conflict(self) -> HostPolicy:
        if self.readable_devices & self.denied_read_devices:
            raise ValueError("readable_devices overlaps denied_read_devices")
        if self.allowed_operations & self.denied_operations:
            raise ValueError("allowed_operations overlaps denied_operations")
        return self


class EffectivePolicy(StrictModel):
    r"""核定后的生效策略 $\pi$，可直接写入 `TaskContract`。

    本对象只表示“Host 允许什么”，不表示“某个具体查询一定成功”：
    查询还要满足参数契约、覆盖条件与当前调查范围 $\rho_t$。

    Attributes:
        readable_devices: 生效可读设备 $R$；非空。
        denied_read_devices: 生效禁止读取设备 $D_{\mathrm{read}}$。
        excluded_fault_targets: 生效排除故障归因设备 $E$。
        allowed_operations: 生效允许操作 $O_{\mathrm{allow}}$；非空。
        denied_operations: 生效禁止操作 $O_{\mathrm{deny}}$。
    """

    readable_devices: frozenset[str] = Field(min_length=1)
    denied_read_devices: frozenset[str] = frozenset()
    excluded_fault_targets: frozenset[str] = frozenset()
    allowed_operations: frozenset[str] = Field(min_length=1)
    denied_operations: frozenset[str] = frozenset()
    allowed_config_sections: frozenset[str] = frozenset()

    @model_validator(mode="after")
    def no_conflict(self) -> EffectivePolicy:
        if self.readable_devices & self.denied_read_devices:
            raise ValueError("readable_devices overlaps denied_read_devices")
        if self.allowed_operations & self.denied_operations:
            raise ValueError("allowed_operations overlaps denied_operations")
        return self


def default_read_policy(
    *, deployed_devices: Collection[str],
    config_sections: frozenset[str] = frozenset(),
) -> HostPolicy:
    """Read-only defaults for a caller-provided inventory, with no configuration grant by default."""
    return HostPolicy(
        readable_devices=_normalize(deployed_devices),
        allowed_operations=frozenset({READ_CLI}),
        allowed_config_sections=config_sections,
    )


def resolve_policy(
    *,
    deployed_devices: Collection[str],
    host_policy: HostPolicy,
    user_constraints: UserTaskConstraints,
    cli_requested_devices: Collection[str] = (),
) -> EffectivePolicy:
    r"""合成生效策略。

    顺序（每一步都只能收窄）：

    1. 部署清单与 Host 基线求交；
    2. CLI 请求收窄；请求了未部署设备直接拒绝；
    3. Question 中的收窄提示求交；若与部署清单无交集则拒绝；
    4. 扣除 Host 与用户禁止读取的设备；
    5. 操作集合：Host 基线 ∩ READ_CLI，再扣除两侧禁止项。

    Args:
        deployed_devices: 运行时发现的可信节点清单。
        host_policy: 可信 Host 授权基线。
        user_constraints: 从 Question 抽取的用户限制候选 $\hat\pi_u$。
        cli_requested_devices: 操作者在命令行点名的设备；只是收窄提示。

    Returns:
        生效策略；其 `readable_devices` 与 `allowed_operations` 均非空。

    Raises:
        PermissionDenied: 请求了未部署设备、收窄后没有可读设备，或没有可用操作。
    """
    deployed = _normalize(deployed_devices)
    readable = deployed & _normalize(host_policy.readable_devices)

    requested = _normalize(cli_requested_devices)
    outside = requested - deployed
    if outside:
        raise PermissionDenied(
            "requested devices are not deployed in this lab: " + ", ".join(sorted(outside))
        )
    if requested:
        readable &= requested

    narrowing = _normalize(user_constraints.requested_devices)
    if narrowing:
        inside = narrowing & deployed
        if not inside:
            raise PermissionDenied(
                "the question restricts investigation to devices outside this lab: "
                + ", ".join(sorted(narrowing))
            )
        readable &= inside

    denied = _normalize(host_policy.denied_read_devices) | _normalize(
        user_constraints.denied_read_devices
    )
    readable -= denied
    if not readable:
        raise PermissionDenied(
            "no readable devices remain after policy resolution; "
            "the task cannot start without authorized read access"
        )

    allowed_operations = (
        frozenset(host_policy.allowed_operations) & {READ_CLI}
    ) - _normalize_operations(
        host_policy.denied_operations
    ) - _normalize_operations(user_constraints.denied_operations)
    if not allowed_operations:
        raise PermissionDenied(
            "no authorized read operation remains after policy resolution; "
            "the task cannot start without an executable read capability"
        )

    return EffectivePolicy(
        readable_devices=readable,
        denied_read_devices=denied,
        excluded_fault_targets=(
            _normalize(host_policy.excluded_fault_targets)
            | _normalize(user_constraints.excluded_fault_targets)
        ) & deployed,
        allowed_operations=allowed_operations,
        allowed_config_sections=host_policy.allowed_config_sections,
        denied_operations=_normalize_operations(host_policy.denied_operations)
        | _normalize_operations(user_constraints.denied_operations),
    )
