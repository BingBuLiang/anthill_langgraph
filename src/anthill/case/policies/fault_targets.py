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

**能力状态（T01 标注）：只有第 1 个生效点已接入。**

| 函数 | 生产调用者 | 状态 |
| --- | --- | --- |
| `fault_search_targets()` | `case/scoping.py` | ✅ 已接入 |
| `ensure_fault_target_allowed()` | 被下面两个函数复用 | ✅ 已实现 |
| `ensure_hypothesis_fault_targets()` | **无**（仅测试） | ⏳ 等 L4 |
| `ensure_decision_fault_target()` | **无**（仅测试） | ⏳ 等 L5 |

第 2、3 个函数已就绪但**还没有调用者**：L4 的假设提议与 L5 的结案闸门尚未
存在（本计划明确不实现 L4/L5）。等 `General Diagnosis` 与 L5 Gate 落地后必须
调用它们，否则 `excluded_fault_targets` 只约束了范围，没有约束最终结论。

**不要把它们塞进 L3 原子验证**：L3 的 Claim/Finding 是“关于设备状态的原子
验证结果”，不是“故障归因”。在 L3 里调用归因校验会把“读到了被排除设备的
证据”误判成“把该设备认定为根因”，直接违背本模块开头的原则。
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

    **状态（T01 标注）**：无生产调用者，仅被单元测试覆盖；等 L4 假设提议
    落地后接入。不要在 L3 验证路径里调用（见模块文档）。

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

    **状态（T01 标注）**：无生产调用者，仅被单元测试覆盖；等 L5 结案闸门
    落地后接入。L3 的 `ABSTAIN` 不是“结案归因”，不要在这里强行调用。

    Raises:
        PermissionDenied: 结论的故障设备被排除。
    """
    ensure_fault_target_allowed(task, fault_target, context="final diagnosis fault target")
