r"""Host 侧策略核定：$\pi=\operatorname{ResolvePolicy}(\pi_{\mathrm{host}},
\hat\pi_u,\mathcal C_t)$。

**职责**

把三方约束合成为一个**生效策略**：

| 来源 | 含义 | 能做什么 |
| --- | --- | --- |
| $\pi_{\mathrm{host}}$ | 可信 Host 策略 | 授予基线读取与操作权限 |
| $\hat\pi_u$ | 用户限制候选 | 只能收窄，不能扩权 |
| $\mathcal C_t$ | 当前已注册能力 | 决定哪些操作真的可执行 |

\[
R=(D_{\mathrm{deployed}}\cap R_{\mathrm{host}})
\cap R_{\mathrm{requested}}
\setminus (D^{\mathrm{host}}_{\mathrm{read}}\cup D^{u}_{\mathrm{read}}),
\]

\[
O_{\mathrm{allow}}=(O_{\mathrm{host}}\cap O_{\mathrm{registered}})
\setminus (O^{\mathrm{host}}_{\mathrm{deny}}\cup O^{u}_{\mathrm{deny}}).
\]

**为什么“设备已部署”不等于“设备可读”**

\[
d\in D_{\mathrm{deployed}}\ \not\Rightarrow\ \operatorname{CanRead}(d,K).
\]

部署清单只回答“这个节点存在”，授权必须由 Host 策略显式给出。本仓库的
`default_lab_host_policy` 把“个人 Containerlab 实验节点全部只读”写成一个
**显式的系统假设**；它不是通用规则，生产环境必须替换成真实的授权来源。

**为什么用户限制只能收窄**

$\hat\pi_u$ 来自自然语言，不能作为授权凭证。用户可以要求“不要读 Core_SW_02”，
这只会让 $R$ 变小；用户不能在 Question 中要求读取自己无权访问的设备。
"""

from __future__ import annotations

from collections.abc import Collection, Iterable

from pydantic import Field, model_validator

from anthill.host.task_constraints import UserTaskConstraints
from anthill.contracts.base import StrictModel
from anthill.contracts.errors import PermissionDenied
from anthill.contracts.network import READ_CLI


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
        allowed_operations: Host 允许的只读能力；仍需与已注册能力求交。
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


def default_lab_host_policy(
    *, deployed_devices: Collection[str], registered_operations: Collection[str],
    config_sections: frozenset[str] = frozenset(),
) -> HostPolicy:
    r"""个人 Containerlab 实验环境的默认 Host 策略。

    **这是系统假设，不是通用规则**

    \[
    R_{\mathrm{host}}=D_{\mathrm{deployed}},
    \qquad
    O_{\mathrm{host}}=O_{\mathrm{registered}}.
    \]

    只有“本仓库由操作者自己部署、Host 就是环境所有者”时才成立。
    生产环境必须由真实授权系统提供 `HostPolicy`，不能复用本函数。
    """
    return HostPolicy(
        readable_devices=_normalize(deployed_devices),
        allowed_operations=frozenset(registered_operations),
        allowed_config_sections=config_sections,
    )


def resolve_policy(
    *,
    deployed_devices: Collection[str],
    host_policy: HostPolicy,
    user_constraints: UserTaskConstraints,
    cli_requested_devices: Collection[str] = (),
    registered_operations: Collection[str],
) -> EffectivePolicy:
    r"""合成生效策略。

    顺序（每一步都只能收窄）：

    1. 部署清单与 Host 基线求交；
    2. CLI 请求收窄；请求了未部署设备直接拒绝；
    3. Question 中的收窄提示求交；若与部署清单无交集则拒绝；
    4. 扣除 Host 与用户禁止读取的设备；
    5. 操作集合：Host 基线 ∩ 已注册能力，再扣除两侧禁止项。

    Args:
        deployed_devices: 运行时发现的可信节点清单。
        host_policy: 可信 Host 授权基线。
        user_constraints: 从 Question 抽取的用户限制候选 $\hat\pi_u$。
        cli_requested_devices: 操作者在命令行点名的设备；只是收窄提示。
        registered_operations: 当前已注册的只读能力。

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

    registered = frozenset(registered_operations) | (
        frozenset({READ_CLI}) if READ_CLI in host_policy.allowed_operations else frozenset()
    )
    allowed_operations = (
        frozenset(host_policy.allowed_operations) & registered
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
        allowed_config_sections=(
            host_policy.allowed_config_sections
            if allowed_operations.intersection({"READ_DEVICE_CONFIG", READ_CLI}) else frozenset()
        ),
        denied_operations=_normalize_operations(host_policy.denied_operations)
        | _normalize_operations(user_constraints.denied_operations),
    )
