r"""`excluded_fault_targets` 的生效点。

**核心原则**

\[
\text{读取设备}\ \neq\ \text{把设备认定为故障根因}.
\]

用户说“不要在 Core_SW_02 上查找故障”，不等于“不要读 Core_SW_02”：

| 操作 | 是否允许 |
| --- | --- |
| 从 Core_SW_02 读取 VRRP 状态 | 若 `CanRead`，允许 |
| 读取 Core_SW_02 的接口 / VLAN 配置作对照 | 若 `CanRead`，允许 |
| 提议 Core_SW_02 是故障根因 | 拒绝 |
| 结论指向 Core_SW_02 的配置错误 | 拒绝 |

因此本模块只校验**归因**，不校验读取；读取由 `ReadPermissionPolicy` 与
`TaskContract.readable_devices` 负责。

**三个生效点**

1. 初始 Scoping：`fault_search_targets = observation_targets - excluded`；
2. L4 假设提议：`ensure_hypothesis_fault_targets` 拒绝被排除的设备；
3. L5 结案：`ensure_decision_fault_target` 拒绝把结论锚在被排除的设备上。

当前仓库只有第 1 个生效点已接入；第 2、3 个函数已就绪，等 General Diagnosis
与 L5 Gate 落地后必须调用它们，否则 `excluded_fault_targets` 只约束了范围，
没有约束最终结论。
"""

from __future__ import annotations

from collections.abc import Iterable

from anthill.contracts.case import TaskContract
from anthill.contracts.errors import PermissionDenied


def fault_search_targets(
    task: TaskContract, devices: Iterable[str]
) -> frozenset[str]:
    r"""在给定设备集合内扣除排除项，得到允许归因的设备集合。

    \[
    D_{\mathrm{fault}}=D_{\mathrm{obs}}\setminus E.
    \]

    结果为空是合法的：用户可以排除全部候选设备，此时系统只能读取对照，
    不能给出指向任何设备的根因结论，最终应 `ABSTAIN`。
    """
    return frozenset(device for device in devices if task.allows_fault_target(device))


def ensure_fault_target_allowed(
    task: TaskContract, device: str, *, context: str = "fault root cause"
) -> None:
    r"""校验某设备是否允许作为故障归因目标。

    Args:
        task: 当前生效的任务契约。
        device: 待归因的设备标识。
        context: 归因语境，只用于错误信息（不属于判定逻辑）。

    Raises:
        PermissionDenied: 设备在 `excluded_fault_targets` 中。
    """
    if device in task.excluded_fault_targets:
        raise PermissionDenied(
            f"EXCLUDED_FAULT_TARGET: {device} may not be named as the {context}"
        )


def ensure_hypothesis_fault_targets(
    task: TaskContract,
    fault_targets: Iterable[str],
    *,
    hypothesis_id: str | None = None,
) -> None:
    r"""L4 假设提议的归因约束校验。

    一个假设可以引用被排除设备上的事实作为背景，但不能把该设备作为
    `fault_target`。因此这里只接收**归因目标**，不接收 Evidence 引用。

    Raises:
        PermissionDenied: 任一归因目标被排除。
    """
    label = f"hypothesis {hypothesis_id}" if hypothesis_id else "hypothesis"
    for device in sorted(set(fault_targets)):
        ensure_fault_target_allowed(task, device, context=f"{label} fault target")


def ensure_decision_fault_target(task: TaskContract, fault_target: str) -> None:
    r"""L5 结案结论的归因约束校验。

    这是最后一道闸门：即使前面漏掉了校验，Host 也必须拒绝把最终结论锚定在
    被排除的设备上。

    Raises:
        PermissionDenied: 结论的故障设备被排除。
    """
    ensure_fault_target_allowed(task, fault_target, context="final diagnosis fault target")
