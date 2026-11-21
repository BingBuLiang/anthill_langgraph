r"""P2-A：Case Context 里上下文需求的身份、状态与版本。

这些测试固定三件事：

1. 需求有**唯一权威记录**：范围只留不可变提议快照，状态只存在于 `CaseContext`；
2. 需求状态与范围版本**相互独立**：回答一条需求不产生新的 $\rho_t$，
   扩域也不清空需求历史；
3. 状态转移与载荷**互相一致**：`RESOLVED` 必须有引用、`BLOCKED` 必须给原因、
   `SUPERSEDED` 必须指向后继，冲突答案不能被悄悄覆盖。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from anthill.case.context import (
    activate_context_need,
    add_context_needs,
    block_context_need,
    initial_case_context,
    resolve_context_need,
    seed_context_needs,
    supersede_context_need,
)
from anthill.case.interpretation import draft_interpretation
from anthill.case.presentation import render_task_initialization
from anthill.case.scoping import initialize_scope, revise_scope
from anthill.contracts.case import TaskContract
from anthill.contracts.context import (
    CaseContext,
    ContextNeed,
    ContextNeedOrigin,
    ContextNeedStatus,
)
from anthill.contracts.errors import ContractViolation
from anthill.contracts.scopes import (
    CandidateDomain,
    CandidateDomainProposal,
    ContextNeedKind,
    ContextNeedProposal,
    InvestigationScope,
    ScopeExpansionRequest,
    ScopePrior,
)

_EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
_NODES = ("CORE_SW_01", "CORE_SW_02", "AGG_SW_01")
_NEED = ContextNeedProposal(
    kind=ContextNeedKind.OBJECT_IDENTITY,
    question="Which VRRP instances and VRIDs correspond to the report?",
    purpose="identify the actual protocol instances",
    related_object_hints=("Core_SW_01", "Core_SW_02", "Vlanif120"),
    related_symptom_indices=(0,),
)
_OTHER_NEED = ContextNeedProposal(
    kind=ContextNeedKind.LOGICAL_RELATION,
    question="Which L2 broadcast domain carries the VRRP advertisements?",
    purpose="understand which links the protocol depends on",
    related_symptom_indices=(0,),
)


def vrrp_task_and_scope(
    *, needs: tuple[ContextNeedProposal, ...] = (_NEED,)
) -> tuple[TaskContract, InvestigationScope]:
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
        prior=ScopePrior(context_need_proposals=needs),
    )
    return task, scope


def seeded_context(
    needs: tuple[ContextNeedProposal, ...] = (_NEED,),
) -> tuple[TaskContract, InvestigationScope, CaseContext]:
    task, scope = vrrp_task_and_scope(needs=needs)
    return task, scope, initial_case_context(case_id="case:vrrp", scope=scope)


def need_id_for(context: CaseContext, question: str) -> str:
    """按问句定位需求身份。

    T07 之后范围里的提议快照有两条来源（内置播种 + Agent 提议），下标不再等于
    “第几条 Agent 提议”，因此测试改按问句定位，而不是硬编码序号。
    """
    for need in context.needs:
        if need.question == question:
            return need.need_id
    raise AssertionError(f"no context need for question: {question}")


# ------------------------------------------------------------------ contracts


def test_resolved_need_requires_a_trusted_reference() -> None:
    with pytest.raises(ValidationError, match="resolution_refs"):
        need_record(status=ContextNeedStatus.RESOLVED)
    record = need_record(status=ContextNeedStatus.RESOLVED, resolution_refs=("observation:1",))
    assert record.resolution_refs == ("observation:1",)


def test_blocked_need_requires_a_reason() -> None:
    with pytest.raises(ValidationError, match="blocked_reason"):
        need_record(status=ContextNeedStatus.BLOCKED)
    with pytest.raises(ValidationError, match="blocked_reason"):
        # 非阻塞状态不能携带阻塞原因，否则状态与载荷互相矛盾。
        need_record(status=ContextNeedStatus.PENDING, blocked_reason="no gateway support")


def test_superseded_need_must_name_its_successor() -> None:
    with pytest.raises(ValidationError, match="superseded_by"):
        need_record(status=ContextNeedStatus.SUPERSEDED)
    with pytest.raises(ValidationError, match="supersede itself"):
        need_record(status=ContextNeedStatus.SUPERSEDED, superseded_by="need:vrrp:1")
    with pytest.raises(ValidationError, match="superseded_by"):
        need_record(status=ContextNeedStatus.PENDING, superseded_by="need:vrrp:2")


def test_pending_need_cannot_claim_an_answer() -> None:
    with pytest.raises(ValidationError, match="only a RESOLVED or SUPERSEDED"):
        need_record(status=ContextNeedStatus.PENDING, resolution_refs=("observation:1",))


def test_seeded_need_must_carry_its_source() -> None:
    with pytest.raises(ValidationError, match="source_refs"):
        need_record(origin=ContextNeedOrigin.INITIAL_SCOPE)
    # 运行时新发现的缺口没有上游工件，允许没有来源引用。
    assert need_record(origin=ContextNeedOrigin.DISCOVERY).source_refs == ()


def test_case_context_has_one_active_record_per_question() -> None:
    first = need_record(need_id="need:vrrp:1")
    duplicate = need_record(need_id="need:vrrp:2", question=first.question.upper() + "  ")

    with pytest.raises(ValidationError, match="must be unique"):
        CaseContext(case_id="case:vrrp", revision=2, needs=(first, duplicate))

    # 被替代的记录退出活跃集合，因此同一个问题可以“重新问一次”。
    superseded = need_record(
        need_id="need:vrrp:2",
        status=ContextNeedStatus.SUPERSEDED,
        superseded_by="need:vrrp:1",
        question=first.question,
    )
    context = CaseContext(case_id="case:vrrp", revision=3, needs=(first, superseded))
    assert len(context.needs) == 2


def test_case_context_rejects_foreign_or_duplicate_ids() -> None:
    with pytest.raises(ValidationError, match="same case"):
        CaseContext(case_id="case:vrrp", revision=1, needs=(need_record(case_id="case:bgp"),))
    with pytest.raises(ValidationError, match="ids must be unique"):
        CaseContext(
            case_id="case:vrrp",
            revision=1,
            needs=(need_record(), need_record()),
        )
    with pytest.raises(ValidationError, match="cannot exceed the context revision"):
        CaseContext(case_id="case:vrrp", revision=0, needs=(need_record(revision=1),))


# ------------------------------------------------------------------ lifecycle


def test_scope_seeds_become_pending_records_with_source_refs() -> None:
    _, scope, context = seeded_context()

    # 快照里的每条提议（内置播种与 Agent 提议）都获得自己的身份。
    assert len(context.needs) == len(scope.context_need_seeds)
    index = scope.context_need_seeds.index(_NEED)
    need = context.need(need_id_for(context, _NEED.question))
    assert need is not None
    assert need.need_id.startswith("need:case:vrrp:")
    assert need.status is ContextNeedStatus.PENDING
    assert need.origin is ContextNeedOrigin.INITIAL_SCOPE
    assert need.source_refs == (f"{scope.scope_id}#context-need[{index}]",)
    # 需求复制了提议的语义，但不复制“提议身份”：它现在有自己的身份与版本。
    assert need.question == _NEED.question
    assert need.revision == 0


def test_resolving_a_need_records_refs_and_bumps_only_its_revision() -> None:
    _, _, context = seeded_context()
    need_id = context.needs[0].need_id

    resolved = resolve_context_need(
        context, need_id, resolution_refs=("observation:vrrp-1",)
    )

    need = resolved.need(need_id)
    assert need is not None
    assert need.status is ContextNeedStatus.RESOLVED
    assert need.resolution_refs == ("observation:vrrp-1",)
    assert need.revision == 1
    assert resolved.revision == context.revision + 1


def test_adding_the_same_question_does_not_create_a_second_record() -> None:
    _, _, context = seeded_context()

    addition = add_context_needs(context, (_NEED,))

    assert addition.added == ()
    assert addition.skipped == (need_id_for(context, _NEED.question),)
    assert addition.context is context


def test_resolved_question_is_not_reopened_by_a_duplicate_proposal() -> None:
    _, _, context = seeded_context()
    need_id = context.needs[0].need_id
    resolved = resolve_context_need(context, need_id, resolution_refs=("observation:1",))

    # 已回答的问题再次被提议时不能变成新的 PENDING，否则会同时存在“已回答”和
    # “待回答”两条记录。
    addition = add_context_needs(resolved, (_NEED,))

    kept = addition.context.need(need_id)
    assert kept is not None
    assert addition.added == ()
    assert addition.context.revision == resolved.revision
    assert kept.status is ContextNeedStatus.RESOLVED


def test_repeated_resolution_is_idempotent_but_a_conflicting_answer_is_rejected() -> None:
    _, _, context = seeded_context()
    need_id = context.needs[0].need_id
    resolved = resolve_context_need(context, need_id, resolution_refs=("observation:1",))

    assert resolve_context_need(
        resolved, need_id, resolution_refs=("observation:1",)
    ) is resolved

    with pytest.raises(ContractViolation, match="CONTEXT_NEED_ANSWER_CONFLICT"):
        resolve_context_need(resolved, need_id, resolution_refs=("observation:2",))


def test_resolution_requires_a_reference() -> None:
    _, _, context = seeded_context()

    with pytest.raises(ContractViolation, match="CONTEXT_NEED_RESOLUTION_REQUIRES_REFS"):
        resolve_context_need(context, context.needs[0].need_id, resolution_refs=("  ",))


def test_blocked_need_can_be_retried_and_explains_itself() -> None:
    _, _, context = seeded_context()
    need_id = context.needs[0].need_id

    blocked = block_context_need(
        context, need_id, reason="no authorized discovery path for VRRP instance ids"
    )
    blocked_need = blocked.need(need_id)
    assert blocked_need is not None
    assert blocked_need.status is ContextNeedStatus.BLOCKED
    assert "no authorized discovery path" in blocked_need.blocked_reason
    # 阻塞不是终态：授权或能力恢复后可以重新推进。
    assert need_id in {need.need_id for need in blocked.open_needs}

    resumed = activate_context_need(blocked, need_id)
    resumed_need = resumed.need(need_id)
    assert resumed_need is not None
    assert resumed_need.status is ContextNeedStatus.ACTIVE
    assert resumed_need.blocked_reason == ""
    assert resumed_need.revision == 2

    with pytest.raises(ContractViolation, match="CONTEXT_NEED_BLOCK_REQUIRES_REASON"):
        block_context_need(context, need_id, reason=" ")


def test_superseding_keeps_history_and_the_answer_trace() -> None:
    _, scope, context = seeded_context()
    old_id = context.needs[0].need_id
    resolved = resolve_context_need(context, old_id, resolution_refs=("observation:1",))

    addition = add_context_needs(
        resolved,
        (
            ContextNeedProposal(
                kind=ContextNeedKind.OBJECT_IDENTITY,
                question="Which VRRP instance owns Vlanif120 on CORE_SW_01?",
                purpose="narrow the identity question after the first answer",
                related_symptom_indices=(0,),
            ),
        ),
        origin=ContextNeedOrigin.SCOPE_REVISION,
        source_refs=(f"{scope.scope_id}#revision-0",),
    )
    assert len(addition.added) == 1
    successor_id = addition.added[0]

    superseded = supersede_context_need(
        addition.context, old_id, by_need_id=successor_id
    )

    old = superseded.need(old_id)
    assert old is not None
    assert old.status is ContextNeedStatus.SUPERSEDED
    assert old.superseded_by == successor_id
    # 被替代不等于被抹掉：它曾经被什么材料回答过，仍然可审计。
    assert old.resolution_refs == ("observation:1",)
    successor = superseded.need(successor_id)
    assert successor is not None
    assert successor.status is ContextNeedStatus.PENDING

    with pytest.raises(ContractViolation, match="ILLEGAL_CONTEXT_NEED_TRANSITION"):
        activate_context_need(superseded, old_id)
    with pytest.raises(ContractViolation, match="CONTEXT_NEED_SELF_SUPERSEDE"):
        supersede_context_need(superseded, old_id, by_need_id=old_id)


def test_unknown_need_and_missing_source_are_rejected() -> None:
    _, scope, context = seeded_context()

    with pytest.raises(ContractViolation, match="UNKNOWN_CONTEXT_NEED"):
        activate_context_need(context, "need:case:vrrp:99")
    with pytest.raises(ContractViolation, match="CONTEXT_NEED_SOURCE_REQUIRED"):
        add_context_needs(
            context, (_OTHER_NEED,), origin=ContextNeedOrigin.SCOPE_REVISION
        )
    # 同一份快照重复播种只会去重，不会复制出一条并行记录。
    again = seed_context_needs(context, scope)
    assert again.added == ()
    assert again.skipped == tuple(need.need_id for need in context.needs)


# ------------------------------------------------------- architecture guards


def test_resolving_context_need_does_not_change_scope_revision() -> None:
    r"""一条需求被回答，不代表调查范围必须改变。"""
    _, scope, context = seeded_context()
    assert scope.revision == 0

    resolved = resolve_context_need(
        context, context.needs[0].need_id, resolution_refs=("observation:1",)
    )

    # 需求版本前进，范围版本不动：三个返回值里根本没有新的 InvestigationScope。
    assert resolved.revision == context.revision + 1
    assert scope.revision == 0
    # Agent 提议原样留在快照里；内置播种的提议同样不可被回答动作改写。
    assert _NEED in scope.context_need_seeds


def test_scope_revision_does_not_reset_context_need_history() -> None:
    r"""调查范围变更不能删除已解决的 Need，也不能把它重置为 PENDING。"""
    task, scope, context = seeded_context((_NEED, _OTHER_NEED))
    first = need_id_for(context, _NEED.question)
    second = need_id_for(context, _OTHER_NEED.question)
    resolved = resolve_context_need(context, first, resolution_refs=("observation:1",))
    blocked = block_context_need(resolved, second, reason="no discovery path yet")

    revised = revise_scope(
        scope,
        ScopeExpansionRequest(
            request_id="expansion-1",
            goal_id="goal:vrrp",
            case_id="case:vrrp",
            current_scope_ref=scope.scope_id,
            base_revision=scope.revision,
            candidate_domains=(
                # 不能再用 FIRST_HOP_REDUNDANCY：T07 的内置播种已经把它放进 Φ₀，
                # 重复提议不构成修订（见 test_repeating_the_same_candidate_domain_...）。
                CandidateDomainProposal(
                    domain=CandidateDomain.ROUTE_PROPAGATION,
                    rationale="the second core switch may lose the redundant prefix",
                    related_symptom_indices=(0,),
                ),
            ),
            rationale="the second core switch may lose the redundant prefix",
        ),
        task=task,
    )

    assert revised.revision == scope.revision + 1
    # 扩域只搬动不可变快照；需求状态与历史原样保留。
    assert revised.context_need_seeds == scope.context_need_seeds
    kept_first = blocked.need(first)
    kept_second = blocked.need(second)
    assert kept_first is not None and kept_second is not None
    assert kept_first.status is ContextNeedStatus.RESOLVED
    assert kept_second.status is ContextNeedStatus.BLOCKED
    assert blocked.revision == context.revision + 2


def test_context_need_has_single_authoritative_record() -> None:
    r"""Scope 与 Case Context 不得分别维护可以独立更新的 Need 状态。"""
    _, scope, context = seeded_context()

    # 提议本身没有身份、状态或版本；范围里存的仍然只是提议。
    for field in ("need_id", "status", "revision", "resolution_refs"):
        assert field not in ContextNeedProposal.model_fields
    assert all(
        not hasattr(seed, "status") and not hasattr(seed, "revision")
        for seed in scope.context_need_seeds
    )
    # 权威记录只有一份：Case Context 里的那条，带自己的身份与状态。
    assert isinstance(context.needs[0], ContextNeed)
    assert context.needs[0].need_id.startswith("need:case:vrrp:")
    # 范围不是第二个状态来源：它没有任何字段可以表达“已解决 / 被阻塞”。
    assert not any(
        field in InvestigationScope.model_fields
        for field in ("context_need_status", "resolved_context_needs", "need_states")
    )


def test_presentation_shows_need_identity_and_status() -> None:
    task, scope, context = seeded_context((_NEED, _OTHER_NEED))
    first = need_id_for(context, _NEED.question)
    second = need_id_for(context, _OTHER_NEED.question)
    context = resolve_context_need(context, first, resolution_refs=("observation:1",))
    context = block_context_need(context, second, reason="no authorized discovery path")

    rendered = render_task_initialization(task=task, scope=scope, case_context=context)

    assert (
        f"context-needs (case context rev {context.revision}, "
        f"{len(context.open_needs)} open):" in rendered
    )
    assert f"- {first} [RESOLVED] OBJECT_IDENTITY" in rendered
    assert "resolved-by: observation:1" in rendered
    assert f"- {second} [BLOCKED] LOGICAL_RELATION" in rendered
    assert "blocked: no authorized discovery path" in rendered
    # 有了 Case Context 就不再重复展示范围里的提议快照。
    assert "context-need-seeds" not in rendered


def need_record(**changes: object) -> ContextNeed:
    values: dict[str, object] = {
        "need_id": "need:vrrp:1",
        "case_id": "case:vrrp",
        "kind": ContextNeedKind.OBJECT_IDENTITY,
        "question": "Which VRRP instances correspond to the report?",
        "purpose": "identify the protocol instances",
        "related_symptom_indices": (0,),
        "origin": ContextNeedOrigin.DISCOVERY,
    }
    values.update(changes)
    return ContextNeed.model_validate(values)
