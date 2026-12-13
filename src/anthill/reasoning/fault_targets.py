"""核定假设和结论的归因目标。读取对照设备的授权由 Host 单独判定。"""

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

    由 L5 对正式结论的故障锚点调用。

    Raises:
        PermissionDenied: 结论的故障设备被排除。
    """
    ensure_fault_target_allowed(task, fault_target, context="final diagnosis fault target")
