"""从冻结任务中投影用户报告的网络意图，保留来源及其可信等级。"""

from __future__ import annotations

from anthill.contracts.case import ReportedContextKind, TaskContract
from anthill.contracts.intent import IntentLevel, IntentOrigin, NetworkIntent


def derive_network_intents(task: TaskContract) -> tuple[NetworkIntent, ...]:
    r"""把 $\eta$ 中的用户报告意图投影成 `NetworkIntent` 记录。

    只处理 `INTENT_ASSUMPTION` 项；每条固定在 `INFERRED`（不是权威约束），
    origin 保留为 `USER_REPORT`，并把依据引用原样带出（`reported-context[i]`）。
    `TaskContract` 冻结不变；本函数不修改 `task.reported_context`。

    Args:
        task: 已冻结的任务契约 $K^{\mathrm{core}}$。

    Returns:
        意图记录元组；没有可投影的意图陈述时为空元组。
    """
    intents: list[NetworkIntent] = []
    for index, item in enumerate(task.reported_context):
        if item.kind is not ReportedContextKind.INTENT_ASSUMPTION:
            continue
        intents.append(
            NetworkIntent(
                intent_id=f"intent:{index}",
                level=IntentLevel.INFERRED,
                statement=item.statement,
                origin=IntentOrigin.USER_REPORT,
                basis_refs=(f"reported-context[{index}]",),
                version=f"task:{task.revision}",
            )
        )
    return tuple(intents)
