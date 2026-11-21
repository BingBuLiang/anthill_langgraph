r"""P2-C3：三类状态的版本协调视图与上下文缺口展示。

这些测试固定三件事：

1. **三个修订号独立**：范围、网络视图、Case Context 各自前进，互不带动；
2. **快照是只读投影**：`ContextRevisions` 不缓存、不提供统一版本号；
3. **缺口按真实状态展示**：`BLOCKED` 仍算未回答，`RESOLVED` 不再出现。
"""

from __future__ import annotations

import json
from pathlib import Path

from anthill.case.context import (
    block_context_need,
    initial_case_context,
    resolve_context_need,
)
from anthill.case.coordination import ContextRevisions, open_context_gaps
from anthill.case.interpretation import draft_interpretation
from anthill.case.presentation import render_task_initialization
from anthill.case.scoping import initialize_scope, revise_scope
from anthill.contracts.case import TaskContract
from anthill.contracts.context import ContextNeedStatus
from anthill.contracts.scopes import (
    CandidateDomain,
    CandidateDomainProposal,
    ContextNeedKind,
    ContextNeedProposal,
    InvestigationScope,
    ScopeExpansionRequest,
    ScopePrior,
)
from anthill.network.context import initial_network_context, register_relations
from anthill.network.derivation import relations_from_reported_context

_EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
_NODES = ("CORE_SW_01", "CORE_SW_02")
_NEED = ContextNeedProposal(
    kind=ContextNeedKind.OBJECT_IDENTITY,
    question="Which VRRP instance owns the reported virtual address?",
    purpose="identify the instance before reading its state",
    related_object_hints=("Vlanif120",),
    related_symptom_indices=(0,),
)
_OTHER_NEED = ContextNeedProposal(
    kind=ContextNeedKind.LOGICAL_RELATION,
    question="Which L2 segment carries the advertisements?",
    purpose="locate the links the protocol depends on",
    related_symptom_indices=(0,),
)


def _need_id(context, question: str) -> str:
    """按问句定位需求身份；快照有两条来源后，下标不再对应“第几条提议”。"""
    for need in context.needs:
        if need.question == question:
            return need.need_id
    raise AssertionError(f"no context need for question: {question}")


def _task_and_scope() -> tuple[TaskContract, InvestigationScope]:
    payload = json.loads((_EXAMPLES / "vrrp_dual_master.json").read_text(encoding="utf-8"))
    interpretation = draft_interpretation(payload["task"]["question"]).require_goal()
    task = TaskContract(
        question=interpretation.question,
        goal=interpretation.goal,
        readable_devices=frozenset({"CORE_SW_01", "CORE_SW_02"}),
        excluded_fault_targets=frozenset({"CORE_SW_02"}),
        output_spec=interpretation.output_spec,
        reported_context=interpretation.reported_context,
    )
    scope = initialize_scope(
        task=task,
        case_id="case:vrrp",
        known_topology=_NODES,
        prior=ScopePrior(context_need_proposals=(_NEED, _OTHER_NEED)),
    )
    return task, scope


def test_revisions_are_read_from_the_three_records_without_synthesis() -> None:
    _, scope = _task_and_scope()
    view = initial_network_context(scope.case_id)
    context = initial_case_context(case_id=scope.case_id, scope=scope)

    revisions = ContextRevisions.of(scope=scope, network_view=view, case_context=context)

    assert revisions.scope_revision == 0
    assert revisions.network_view_revision == 0
    # 每条需求播种都会前进一次版本，因此这里按记录的真实修订号断言。
    assert revisions.case_context_revision == context.revision
    assert revisions.label() == (
        f"scope=rev 0 | network-view=rev 0 | case-context=rev {context.revision}"
    )


def test_absent_records_are_not_reported_as_revision_zero() -> None:
    _, scope = _task_and_scope()

    revisions = ContextRevisions.of(scope=scope)

    assert revisions.network_view_revision is None
    assert revisions.case_context_revision is None
    assert "network-view=rev (none)" in revisions.label()
    assert "case-context=rev (none)" in revisions.label()


def test_answer_scope_and_view_revisions_move_independently() -> None:
    task, scope = _task_and_scope()
    context = initial_case_context(case_id=scope.case_id, scope=scope)
    need_id = context.needs[0].need_id

    resolved = resolve_context_need(context, need_id, resolution_refs=("evidence:1",))
    revised_scope = revise_scope(
        scope,
        ScopeExpansionRequest(
            request_id="req:1",
            goal_id="goal:vrrp",
            case_id=scope.case_id,
            current_scope_ref=scope.scope_id,
            base_revision=scope.revision,
            candidate_domains=(
                # FIRST_HOP_REDUNDANCY 已在 T07 的内置 Φ₀ 里；用一个还没被播种的
                # 领域，才能观察“增补方向”对范围版本的影响。
                CandidateDomainProposal(
                    domain=CandidateDomain.ROUTE_PROPAGATION,
                    rationale="the reported role conflict changes which path is preferred",
                    related_symptom_indices=(0,),
                ),
            ),
            rationale="the reported role conflict changes which path is preferred",
        ),
        task=task,
    )

    revisions = ContextRevisions.of(
        scope=revised_scope,
        network_view=initial_network_context(scope.case_id),
        case_context=resolved,
    )

    # 回答需求：只动 Case Context；增补方向：只动 Scope；视图两边都不动。
    assert revisions.scope_revision == 1
    assert revisions.network_view_revision == 0
    assert revisions.case_context_revision == context.revision + 1


def test_context_gaps_include_blocked_needs_and_exclude_resolved_ones() -> None:
    _, scope = _task_and_scope()
    context = initial_case_context(case_id=scope.case_id, scope=scope)
    # 快照里既有内置播种也有 Agent 提议：按问句取两条具体需求，不依赖下标。
    first = _need_id(context, _NEED.question)
    second = _need_id(context, _OTHER_NEED.question)

    resolved = resolve_context_need(context, first, resolution_refs=("evidence:1",))
    blocked = block_context_need(resolved, second, reason="no discovery path yet")
    gaps = open_context_gaps(blocked)

    assert second in [need.need_id for need in gaps]
    assert all(need.need_id != first for need in gaps)
    assert blocked.need(second).status is ContextNeedStatus.BLOCKED
    assert all(need.status is not ContextNeedStatus.RESOLVED for need in gaps)


def test_render_shows_three_revisions_and_the_current_gap_count() -> None:
    task, scope = _task_and_scope()
    context = initial_case_context(case_id=scope.case_id, scope=scope)
    first = _need_id(context, _NEED.question)
    second = _need_id(context, _OTHER_NEED.question)
    resolved = resolve_context_need(context, first, resolution_refs=("evidence:1",))
    blocked = block_context_need(resolved, second, reason="no discovery path yet")
    derivation = relations_from_reported_context(
        case_id=scope.case_id,
        reported_context=task.reported_context,
        known_devices=_NODES,
    )
    view = register_relations(initial_network_context(scope.case_id), derivation.relations).view

    answer = render_task_initialization(
        task=task, scope=scope, case_context=blocked, network_context=view
    )

    assert f"revisions: scope=rev {scope.revision} | network-view=rev {view.revision}" in answer
    assert f"case-context=rev {blocked.revision}" in answer
    assert f"context-gaps: {len(open_context_gaps(blocked))} open (blocked: 1)" in answer
