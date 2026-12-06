r"""P2-A Case Context：上下文需求的身份、状态与版本。

**职责**

```text
InvestigationScope.context_need_seeds     # 不可变的 N_0 提议快照
        │ seed_context_needs()
        ▼
CaseContext.needs                         # 唯一权威记录
        │ activate / resolve / block / supersede
        ▼
新版本 CaseContext（revision + 1）
```

本模块是 Host 侧唯一的 Need 状态入口。任何“这条上下文问题解决了吗”的答案都只能
写进 `CaseContext`，不能写到 `InvestigationScope` 上：

\[
\Delta N_t\ \not\Rightarrow\ \Delta\rho_t .
\]

**状态机**

| 当前状态 | 允许转移到 |
| --- | --- |
| `PENDING` | `ACTIVE`、`RESOLVED`、`BLOCKED`、`SUPERSEDED` |
| `ACTIVE` | `RESOLVED`、`BLOCKED`、`SUPERSEDED` |
| `BLOCKED` | `ACTIVE`、`RESOLVED`、`SUPERSEDED` |
| `RESOLVED` | `SUPERSEDED` |
| `SUPERSEDED` | 无（终态） |

`PENDING → RESOLVED` 是合法的：某些发现路径一次就给出了答案，不必先标记
“正在查”。`BLOCKED → ACTIVE` 也是合法的：阻塞是“现在不行”。

**幂等**

重复提交同一个结果不算错误：把已 `RESOLVED` 的需求用**相同** `resolution_refs`
再提交一次，返回原对象（不涨版本）；用不同引用再提交则是冲突，直接拒绝——
两条互相矛盾的答案不能都算“已解决”。

**版本语义**

- 聚合修订号 `CaseContext.revision` 只在成功提交时加一；
- 单条需求的 `revision` 只在它自身的状态变化时加一；
- 两者都不影响 `InvestigationScope.revision`。

**本模块不做的事**

- 不判断“这个问题重不重要”：那是 Scope 初始化与 General Diagnosis 的事；
- 不判断“答案够不够可信”：`resolution_refs` 必须指向 Evidence / Observation 等
  可信工件，但凭证是否真的支持结论由下游校验；
- 不选择发现路径，也不调用 Gateway：那是 P3 的 Context Discovery。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from anthill.contracts.context import (
    CaseContext,
    ContextBlockReason,
    ContextNeed,
    ContextNeedOrigin,
    ContextNeedStatus,
)
from anthill.contracts.errors import ContractViolation
from anthill.contracts.scopes import (
    ContextNeedKind,
    ContextNeedProposal,
    InvestigationScope,
)

_TRANSITIONS: Mapping[ContextNeedStatus, frozenset[ContextNeedStatus]] = {
    ContextNeedStatus.PENDING: frozenset(
        {
            ContextNeedStatus.ACTIVE,
            ContextNeedStatus.RESOLVED,
            ContextNeedStatus.BLOCKED,
            ContextNeedStatus.SUPERSEDED,
        }
    ),
    ContextNeedStatus.ACTIVE: frozenset(
        {
            ContextNeedStatus.RESOLVED,
            ContextNeedStatus.BLOCKED,
            ContextNeedStatus.SUPERSEDED,
        }
    ),
    ContextNeedStatus.BLOCKED: frozenset(
        {
            ContextNeedStatus.ACTIVE,
            ContextNeedStatus.RESOLVED,
            ContextNeedStatus.SUPERSEDED,
        }
    ),
    ContextNeedStatus.RESOLVED: frozenset({ContextNeedStatus.SUPERSEDED}),
    ContextNeedStatus.SUPERSEDED: frozenset(),
}


@dataclass(frozen=True, slots=True)
class NeedAddition:
    r"""一次加入需求的结果。

    Attributes:
        context: 加入后的 Case Context；没有任何新增时与输入相同（版本不变）。
        added: 新分配的 `need_id`，按加入顺序。
        skipped: 因为已存在等价记录而跳过的提议所对应的既有 `need_id`。
    """

    context: CaseContext
    added: tuple[str, ...] = ()
    skipped: tuple[str, ...] = ()


def initial_case_context(*, case_id: str, scope: InvestigationScope) -> CaseContext:
    r"""由初始范围的需求快照播种 Case Context。

    每条提议变成一条 `PENDING` 记录，并带上指回范围提议的 `source_refs`。
    “已被接受为调查需求”不等于“问题真实存在缺口”，更不等于“已经有答案”，
    因此初始状态一律是 `PENDING`。

    Args:
        case_id: Case 身份。
        scope: 初始范围 $\rho_0$；只读取它的 `context_need_seeds` 与 `scope_id`。

    Returns:
        新的 Case Context；没有提议时为空集合、修订号为 0。
    """
    context = CaseContext(case_id=case_id)
    return seed_context_needs(context, scope).context


def seed_context_needs(
    context: CaseContext,
    scope: InvestigationScope,
    *,
    origin: ContextNeedOrigin = ContextNeedOrigin.INITIAL_SCOPE,
) -> NeedAddition:
    r"""把某份范围里的需求提议播种进 Case Context。

    用于两处：初始化（`INITIAL_SCOPE`）与扩域时随新版本范围一并加入
    （`SCOPE_REVISION`）。重复提议会被去重，不会产生第二条并行记录。

    Args:
        context: 当前 Case Context。
        scope: 提供 `context_need_seeds` 的范围版本。
        origin: 这批需求的来源类型。

    Returns:
        加入结果；`source_refs` 记录 `scope_id` 与该提议在快照中的下标。
    """
    current = context
    added: list[str] = []
    skipped: list[str] = []
    for index, proposal in enumerate(scope.context_need_seeds):
        addition = add_context_needs(
            current,
            (proposal,),
            origin=origin,
            source_refs=(f"{scope.scope_id}#context-need[{index}]",),
        )
        current = addition.context
        added.extend(addition.added)
        skipped.extend(addition.skipped)
    return NeedAddition(context=current, added=tuple(added), skipped=tuple(skipped))


def add_context_needs(
    context: CaseContext,
    proposals: Sequence[ContextNeedProposal],
    *,
    origin: ContextNeedOrigin = ContextNeedOrigin.DISCOVERY,
    source_refs: Sequence[str] = (),
) -> NeedAddition:
    r"""把提议加入 Case Context；同一问题只保留一条活跃记录。

    去重键是 $(\kappa,\operatorname{norm}(q))$，并且**跨状态**生效：
    已经 `RESOLVED` 的问题不会被重新加一条 `PENDING`，否则同一个问题会同时拥有
    一条“已回答”和一条“待回答”的记录。只有 `SUPERSEDED` 的记录不参与去重，
    因为它已经退出活跃集合。

    Args:
        context: 当前 Case Context。
        proposals: 待加入的提议。
        origin: 这批需求的来源类型。
        source_refs: 上游工件引用；`DISCOVERY` 允许为空，其余来源必须非空。

    Returns:
        加入结果。没有新增时 `context` 与输入完全相同。
    """
    if origin is not ContextNeedOrigin.DISCOVERY and not source_refs:
        raise ContractViolation(
            f"CONTEXT_NEED_SOURCE_REQUIRED: {origin.value} needs source_refs"
        )
    current = context
    added: list[str] = []
    skipped: list[str] = []
    for proposal in proposals:
        key = (proposal.kind, proposal.question.strip().casefold())
        existing = _find_by_key(current, key)
        if existing is not None:
            skipped.append(existing.need_id)
            continue
        need = ContextNeed(
            need_id=_next_need_id(current),
            case_id=current.case_id,
            kind=proposal.kind,
            question=proposal.question.strip(),
            purpose=proposal.purpose,
            related_object_hints=proposal.related_object_hints,
            related_symptom_indices=proposal.related_symptom_indices,
            answer_target=proposal.answer_target,
            origin=origin,
            source_refs=tuple(source_refs),
            status=ContextNeedStatus.PENDING,
        )
        current = _commit(current, need)
        added.append(need.need_id)
    return NeedAddition(context=current, added=tuple(added), skipped=tuple(skipped))


def activate_context_need(context: CaseContext, need_id: str) -> CaseContext:
    r"""标记“正在尝试回答这条需求”（`PENDING` / `BLOCKED` → `ACTIVE`）。"""
    return _transition(context, need_id, ContextNeedStatus.ACTIVE)


def resolve_context_need(
    context: CaseContext, need_id: str, *, resolution_refs: Sequence[str]
) -> CaseContext:
    r"""用可信材料回答一条需求（→ `RESOLVED`）。

    Args:
        context: 当前 Case Context。
        need_id: 需求身份。
        resolution_refs: 回答该问题所依据的材料引用；必须非空。

    Returns:
        新版本 Case Context。

    Raises:
        ContractViolation: 引用为空（`CONTEXT_NEED_RESOLUTION_REQUIRES_REFS`）、
            未知身份、非法转移，或与既有答案冲突（`CONTEXT_NEED_ANSWER_CONFLICT`）。
    """
    refs = tuple(dict.fromkeys(ref.strip() for ref in resolution_refs if ref.strip()))
    if not refs:
        raise ContractViolation(
            "CONTEXT_NEED_RESOLUTION_REQUIRES_REFS: resolving a context need needs at "
            "least one trusted material reference"
        )
    need = _require(context, need_id)
    if need.status is ContextNeedStatus.RESOLVED:
        if need.resolution_refs == refs:
            return context
        raise ContractViolation(
            f"CONTEXT_NEED_ANSWER_CONFLICT: {need_id} is already resolved by "
            f"{', '.join(need.resolution_refs)}"
        )
    return _transition(context, need_id, ContextNeedStatus.RESOLVED, resolution_refs=refs)


def block_context_need(
    context: CaseContext,
    need_id: str,
    *,
    reason: str,
    code: ContextBlockReason | None = None,
) -> CaseContext:
    """记录当前阻塞原因；相同原因重复提交保持幂等。"""
    detail = reason.strip()
    if not detail:
        raise ContractViolation(
            "CONTEXT_NEED_BLOCK_REQUIRES_REASON: a blocked need must say why"
        )
    need = _require(context, need_id)
    if need.status is ContextNeedStatus.BLOCKED:
        if (need.block_code, need.blocked_reason) == (code, detail):
            return context
        return _commit(
            context,
            _copy_need(
                need, revision=need.revision + 1, blocked_reason=detail, block_code=code
            ),
        )
    return _transition(
        context, need_id, ContextNeedStatus.BLOCKED, blocked_reason=detail, block_code=code
    )


def supersede_context_need(
    context: CaseContext, need_id: str, *, by_need_id: str
) -> CaseContext:
    r"""用另一条需求取代这条（→ `SUPERSEDED`），保留历史以便审计。"""
    if by_need_id == need_id:
        raise ContractViolation(f"CONTEXT_NEED_SELF_SUPERSEDE: {need_id}")
    successor = _require(context, by_need_id)
    if successor.status is ContextNeedStatus.SUPERSEDED:
        raise ContractViolation(
            f"CONTEXT_NEED_SUPERSEDED_TARGET: {by_need_id} is itself superseded"
        )
    return _transition(context, need_id, ContextNeedStatus.SUPERSEDED, superseded_by=by_need_id)


# --------------------------------------------------------------- internals


def _require(context: CaseContext, need_id: str) -> ContextNeed:
    need = context.need(need_id)
    if need is None:
        raise ContractViolation(f"UNKNOWN_CONTEXT_NEED: {need_id}")
    return need


def _find_by_key(
    context: CaseContext, key: tuple[ContextNeedKind, str]
) -> ContextNeed | None:
    for need in context.needs:
        if need.status is ContextNeedStatus.SUPERSEDED:
            continue
        if need.dedup_key == key:
            return need
    return None


def _next_need_id(context: CaseContext) -> str:
    r"""分配 `need:<case_id>:<序号>`；序号取既有记录最大值加一，不回收。"""
    prefix = f"need:{context.case_id}:"
    ordinals = [
        int(need.need_id[len(prefix) :])
        for need in context.needs
        if need.need_id.startswith(prefix) and need.need_id[len(prefix) :].isdigit()
    ]
    return f"{prefix}{max(ordinals, default=0) + 1}"


def _transition(
    context: CaseContext,
    need_id: str,
    target: ContextNeedStatus,
    *,
    resolution_refs: tuple[str, ...] | None = None,
    blocked_reason: str = "",
    block_code: ContextBlockReason | None = None,
    superseded_by: str | None = None,
) -> CaseContext:
    r"""把一条需求迁移到 `target`，返回新的 Case Context。

    幂等：目标状态与载荷都相同时返回原对象，不产生新版本。载荷换了的重复提交
    由调用方判定冲突（见 `resolve_context_need`）。

    `resolution_refs=None` 表示“沿用原值”：被替代的需求保留它曾被回答的痕迹，
    而 `PENDING` / `ACTIVE` / `BLOCKED` 本来就不携带引用。
    """
    need = _require(context, need_id)
    if need.status is target:
        return context
    if target not in _TRANSITIONS[need.status]:
        raise ContractViolation(
            f"ILLEGAL_CONTEXT_NEED_TRANSITION: {need.status.value} -> {target.value} "
            f"({need_id})"
        )
    updated = _copy_need(
        need,
        status=target,
        revision=need.revision + 1,
        resolution_refs=(
            need.resolution_refs if resolution_refs is None else resolution_refs
        ),
        blocked_reason=blocked_reason,
        block_code=block_code,
        superseded_by=superseded_by,
    )
    return _commit(context, updated)


def _commit(context: CaseContext, updated: ContextNeed) -> CaseContext:
    r"""用一条新记录替换同身份旧记录；身份不存在时追加。聚合修订号加一。"""
    if context.need(updated.need_id) is None:
        needs = (*context.needs, updated)
    else:
        needs = tuple(
            updated if need.need_id == updated.need_id else need
            for need in context.needs
        )
    return CaseContext(
        case_id=context.case_id, revision=context.revision + 1, needs=needs, leads=context.leads
    )


def _copy_need(need: ContextNeed, **changes: Any) -> ContextNeed:
    r"""显式重建记录，而不是 `model_copy(update=...)`。

    `model_copy` 不重新执行校验（见 `StrictModel` 的说明），用它改状态就会绕过
    “`RESOLVED` 必须有引用”这类不变量。这里逐字段重建，确保新版本一定经过校验。
    """
    values: dict[str, Any] = {
        field: getattr(need, field) for field in ContextNeed.model_fields
    }
    values.update(changes)
    return ContextNeed(**values)
