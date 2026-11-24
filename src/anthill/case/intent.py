r"""网络意图 $\widehat I_t$ 在 Case 层的**只读投影与受约束提议**。

本模块只做两件事，都**不写回** `TaskContract`：

1. `derive_network_intents(task)`：从冻结契约 $\eta$ 的
   `INTENT_ASSUMPTION` 项投影出意图记录（用户报告 → `INFERRED`，
   origin=`USER_REPORT`，绝不自动升级为权威 `EXPLICIT`）；
2. `propose_inferred_intent` / `promote_intent`：给 Agent 一个**只能提议
   `INFERRED`、不能升级 `EXPLICIT`** 的受约束入口（升级由契约校验器
   与 `promote_intent` 双重拒绝）。

**与 TaskPolicy / ReportedContext 的边界**

- 用户“不要做 X”落在 $\pi$（`UserTaskConstraints`），不在这里；
- 本模块生成的意图是 $\eta$ 的**分层投影**，不改写 $\eta$、不改写 $\pi$、
  不改写 $g$；投影失败（没有意图陈述）时返回空元组，不表示“意图不存在”。
"""

from __future__ import annotations

from collections.abc import Sequence

from anthill.contracts.case import ReportedContextKind, TaskContract
from anthill.contracts.claims import ObjectRef
from anthill.contracts.errors import ContractViolation
from anthill.contracts.intent import IntentCategory, IntentLevel, IntentOrigin, NetworkIntent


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


def propose_inferred_intent(
    *,
    intent_id: str,
    statement: str,
    scope_refs: Sequence[ObjectRef] = (),
    category: IntentCategory = IntentCategory.UNSPECIFIED,
    basis_refs: Sequence[str] = (),
) -> NetworkIntent:
    r"""Agent 提议一条 `INFERRED` 意图的受约束入口。

    提议永远落在 `INFERRED`（origin=`AGENT_INFERENCE`），无法在此表达
    `EXPLICIT`；任何把结果改成 `EXPLICIT` 的尝试都会在构造时被校验器拒绝，
    或经 `promote_intent` 显式拒绝。
    """
    return NetworkIntent(
        intent_id=intent_id,
        level=IntentLevel.INFERRED,
        statement=statement,
        scope_refs=tuple(scope_refs),
        category=category,
        origin=IntentOrigin.AGENT_INFERENCE,
        basis_refs=tuple(basis_refs),
    )


def promote_intent(intent: NetworkIntent, *, level: IntentLevel) -> NetworkIntent:
    r"""意图分层迁移；只允许向 `UNKNOWN` 迁移或维持，禁止非法升级到 `EXPLICIT`。

    Raises:
        ContractViolation: 把非 `HOST_DECLARED` 来源的意图升级为 `EXPLICIT`。
    """
    if level is IntentLevel.EXPLICIT and intent.origin is not IntentOrigin.HOST_DECLARED:
        raise ContractViolation(
            "INTENT_UPGRADE_DENIED: only a HOST_DECLARED source may mark an intent EXPLICIT; "
            "an agent or user report cannot promote an inferred intent"
        )
    return intent.model_copy(update={"level": level})
