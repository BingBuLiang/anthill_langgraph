r"""P2-C1：候选机制领域 $\Phi_t$ 随范围版本演进，但不被关系视图自动改写。

这些测试固定四件事：

1. **只有内容真的变了才涨版本**：重复提议同一候选域返回原范围，不制造空修订；
2. **域修订与足迹修订解耦**：只增补 $\Phi_t$ 时不扩足迹、不改需求快照；
3. **就绪状态不被方向改变**：`DISCOVERY_REQUIRED` / `BLOCKED` 不会因为多了一个
   调查方向就变成 `READY`；
4. **关系不自动产生方向**：新增网络关系只涨视图版本，$\Phi_t$ 与 $\rho_t$ 不动。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from anthill.case.interpretation import draft_interpretation
from anthill.case.scoping import initialize_scope, revise_scope
from anthill.contracts.case import ReportedContextItem, ReportedContextKind, TaskContract
from anthill.contracts.errors import ContractViolation
from anthill.contracts.scopes import (
    CandidateDomain,
    CandidateDomainProposal,
    InvestigationScope,
    InvestigationTarget,
    ScopeExpansionRequest,
    ScopePrior,
    ScopeReadiness,
)
from anthill.network.context import initial_network_context, register_relations
from anthill.network.derivation import relations_from_reported_context

_EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
_NODES = ("CORE_SW_01", "CORE_SW_02", "AGG_SW_01")
_PROPAGATION = CandidateDomainProposal(
    domain=CandidateDomain.ROUTE_PROPAGATION,
    rationale="the reported dual-master changes which router owns the virtual MAC",
    related_symptom_indices=(0,),
)
_POLICY = CandidateDomainProposal(
    domain=CandidateDomain.ROUTING_POLICY,
    rationale="the backup router may filter the advertisements it relays",
    related_symptom_indices=(0,),
)
#: VRRP 症状的内置播种方向（T07）。测试用它表达“Φ₀ 的基线”，避免把播种内容
#: 硬编码成一组字面量后，规则一改就全红。
_SEEDED_DOMAINS = (
    CandidateDomain.FIRST_HOP_REDUNDANCY,
    CandidateDomain.L2_CONNECTIVITY,
)
_OUT_OF_RANGE = CandidateDomainProposal(
    domain=CandidateDomain.FORWARDING,
    rationale="forwarding is always worth a look",
    related_symptom_indices=(7,),
)


def _task_and_scope(
    *domain_proposals: CandidateDomainProposal,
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
        prior=ScopePrior(candidate_domains=domain_proposals),
    )
    return task, scope


def _request(
    scope: InvestigationScope,
    *,
    base_revision: int | None = None,
    targets: tuple[InvestigationTarget, ...] = (),
    domains: tuple[CandidateDomainProposal, ...] = (),
    rationale: str = "the new direction explains the reported symptom",
) -> ScopeExpansionRequest:
    return ScopeExpansionRequest(
        request_id="req:revision",
        goal_id="goal:vrrp",
        case_id=scope.case_id,
        current_scope_ref=scope.scope_id,
        base_revision=scope.revision if base_revision is None else base_revision,
        proposed_targets=targets,
        candidate_domains=domains,
        rationale=rationale,
    )


def _empty_scope(*, readiness: ScopeReadiness, detail: str) -> InvestigationScope:
    return InvestigationScope(
        scope_id="scope:case:vrrp:0",
        case_id="case:vrrp",
        revision=0,
        observation_targets=frozenset(),
        readiness=readiness,
        readiness_detail=detail,
    )


# --------------------------------------------------------------- domain revision


def test_adding_a_candidate_domain_bumps_the_scope_revision_once() -> None:
    task, scope = _task_and_scope()
    revised = revise_scope(scope, _request(scope, domains=(_PROPAGATION,)), task=task)

    assert revised.revision == scope.revision + 1
    # T07 之后 Φ₀ 已经带内置播种的方向，修订只是在它之上增补。
    assert revised.candidate_domains == (*scope.candidate_domains, _PROPAGATION)
    # 只改方向：足迹、故障归因范围与需求快照都不动。
    assert revised.observation_targets == scope.observation_targets
    assert revised.fault_search_targets == scope.fault_search_targets
    assert revised.context_need_seeds == scope.context_need_seeds
    assert revised.ready


def test_repeating_the_same_candidate_domain_is_not_a_revision() -> None:
    task, scope = _task_and_scope()
    first = revise_scope(scope, _request(scope, domains=(_PROPAGATION,)), task=task)

    repeat = revise_scope(first, _request(first, domains=(_PROPAGATION,)), task=task)

    # 内容相同：返回原范围，不制造一个只有 rationale 不同的新版本。
    assert repeat is first
    assert repeat.revision == first.revision
    assert repeat.candidate_domains == first.candidate_domains
    assert _PROPAGATION in repeat.candidate_domains
    # 拒绝理由没有被写回旧版本——历史是只读的。
    assert "already in scope" not in repeat.rationale


def test_a_revision_must_be_based_on_the_current_revision() -> None:
    task, scope = _task_and_scope()
    first = revise_scope(scope, _request(scope, domains=(_PROPAGATION,)), task=task)

    with pytest.raises(ContractViolation, match="SCOPE_REVISION_MISMATCH"):
        revise_scope(
            first,
            _request(first, base_revision=scope.revision, domains=(_POLICY,)),
            task=task,
        )


def test_a_revision_needs_targets_or_domains() -> None:
    task, scope = _task_and_scope()

    with pytest.raises(ValidationError, match="needs new observation targets"):
        _request(scope)


def test_out_of_range_symptom_drops_only_that_proposal() -> None:
    task, scope = _task_and_scope()
    revised = revise_scope(
        scope,
        _request(scope, domains=(_PROPAGATION, _OUT_OF_RANGE)),
        task=task,
    )

    assert revised.revision == scope.revision + 1
    assert revised.candidate_domains == (*scope.candidate_domains, _PROPAGATION)
    # 被拒绝的提议留痕，供审计；它没有进入 Φ。
    assert "FORWARDING dropped" in revised.rationale
    assert "out of range" in revised.rationale


def test_domain_only_revision_keeps_a_discovery_required_scope() -> None:
    task, _ = _task_and_scope()
    empty = _empty_scope(
        readiness=ScopeReadiness.DISCOVERY_REQUIRED,
        detail="no reported object could be bound to a readable device",
    )

    revised = revise_scope(empty, _request(empty, domains=(_PROPAGATION,)), task=task)

    assert revised.revision == empty.revision + 1
    assert revised.candidate_domains == (_PROPAGATION,)
    # 多了一个调查方向，不等于有了可调查对象。
    assert revised.readiness is ScopeReadiness.DISCOVERY_REQUIRED
    assert revised.readiness_detail == empty.readiness_detail
    assert revised.observation_targets == frozenset()


def test_domain_only_revision_does_not_unblock_a_blocked_scope() -> None:
    task, _ = _task_and_scope()
    blocked = InvestigationScope(
        scope_id="scope:case:vrrp:0",
        case_id="case:vrrp",
        revision=0,
        observation_targets=frozenset({"CORE_SW_01"}),
        readiness=ScopeReadiness.BLOCKED,
        readiness_detail="no registered capability can read the VRRP instance table",
    )

    revised = revise_scope(blocked, _request(blocked, domains=(_POLICY,)), task=task)

    assert revised.revision == blocked.revision + 1
    # 阻塞来自授权 / 能力，不来自缺少调查方向。
    assert revised.readiness is ScopeReadiness.BLOCKED
    assert revised.readiness_detail == blocked.readiness_detail


def test_targets_and_domains_can_be_revised_together() -> None:
    task, scope = _task_and_scope()

    revised = revise_scope(
        scope,
        _request(
            scope,
            targets=(InvestigationTarget(device="CORE_SW_02"),),
            domains=(_POLICY,),
        ),
        task=task,
    )

    assert revised.revision == scope.revision + 1
    assert revised.observation_targets == frozenset({"CORE_SW_01", "CORE_SW_02"})
    assert revised.candidate_domains == (*scope.candidate_domains, _POLICY)
    assert revised.ready
    # CORE_SW_02 在 E 中：可以观察，但不能作为故障归因目标。
    assert "CORE_SW_02" not in revised.fault_search_targets


# ------------------------------------------------------------ relation boundary


def test_a_new_network_relation_does_not_touch_scope_or_candidate_domains() -> None:
    task, scope = _task_and_scope()
    hint = ReportedContextItem(
        kind=ReportedContextKind.TOPOLOGY_HINT,
        statement="Core_SW_01 is connected to Core_SW_02.",
        source_text="Core_SW_01 is connected to Core_SW_02.",
    )
    task = task.model_copy(update={"reported_context": (*task.reported_context, hint)})
    derivation = relations_from_reported_context(
        case_id=scope.case_id,
        reported_context=task.reported_context,
        known_devices=_NODES,
    )
    view = register_relations(initial_network_context(scope.case_id), derivation.relations).view

    # 关系只是网络上下文：它不会自己变成调查方向，也不会产生新的范围版本。
    assert len(derivation.relations) == 1
    assert view.revision == 1
    assert scope.revision == 0
    # Φ₀ 只有内置播种给的方向；这条拓扑提示没有增补任何领域。
    assert {proposal.domain for proposal in scope.candidate_domains} == set(_SEEDED_DOMAINS)
    assert CandidateDomain.ROUTE_PROPAGATION not in scope.candidate_domains and (
        CandidateDomain.ROUTE_PROPAGATION not in _SEEDED_DOMAINS
    )
