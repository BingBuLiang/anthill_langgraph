r"""P1-B / P1-C：`ScopePrior` 的提议契约与 Host 核定。

这些测试固定四件事：

1. 提议必须能说明理由、必须关联真实存在的症状下标；
2. 候选机制领域 $\Phi$ 不是协议域，也不是假设；
3. 上下文需求 $N$ 在范围里只是提议快照，没有身份与生命周期状态；
4. 核定只做结构、身份与去重校验，核定通过不等于“已验证”。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from anthill.case.interpretation import draft_interpretation
from anthill.case.policies.resolution import default_lab_host_policy, resolve_policy
from anthill.case.presentation import render_task_initialization
from anthill.case.scoping import initialize_scope
from anthill.case.scoping_prior import review_scope_prior
from anthill.contracts.case import TaskContract
from anthill.contracts.scopes import (
    CandidateDomain,
    CandidateDomainProposal,
    ContextNeedKind,
    ContextNeedProposal,
    NeedAnswerTarget,
    ScopePrior,
)

_EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
_VRRP_NODES = ("CORE_SW_01", "CORE_SW_02", "AGG_SW_01")
_OPERATIONS = frozenset({"READ_BGP_ROUTE", "READ_BGP_PEER_STATUS"})


def question(name: str) -> str:
    payload = json.loads((_EXAMPLES / f"{name}.json").read_text(encoding="utf-8"))
    return payload["task"]["question"]


def vrrp_task() -> TaskContract:
    draft = draft_interpretation(question("vrrp_dual_master"))
    policy = resolve_policy(
        deployed_devices=_VRRP_NODES,
        host_policy=default_lab_host_policy(
            deployed_devices=_VRRP_NODES, registered_operations=_OPERATIONS
        ),
        user_constraints=draft.requested_constraints,
        cli_requested_devices=frozenset({"CORE_SW_01", "CORE_SW_02"}),
        registered_operations=_OPERATIONS,
    )
    interpretation = draft.require_goal()
    return TaskContract(
        question=interpretation.question,
        goal=interpretation.goal,
        readable_devices=policy.readable_devices,
        denied_read_devices=policy.denied_read_devices,
        excluded_fault_targets=policy.excluded_fault_targets,
        allowed_operations=policy.allowed_operations,
        denied_operations=policy.denied_operations,
        output_spec=interpretation.output_spec,
        reported_context=interpretation.reported_context,
    )


def vrrp_prior() -> ScopePrior:
    return ScopePrior(
        observation_targets=("CORE_SW_01", "CORE_SW_02"),
        fault_search_targets=("CORE_SW_01",),
        protocol_domains=("VRRP",),
        candidate_domains=(
            CandidateDomainProposal(
                domain=CandidateDomain.FIRST_HOP_REDUNDANCY,
                rationale="the report concerns a VRRP role conflict",
                related_symptom_indices=(0,),
            ),
            CandidateDomainProposal(
                domain=CandidateDomain.L2_CONNECTIVITY,
                rationale="VRRP control traffic depends on the L2 broadcast domain",
                related_symptom_indices=(0,),
            ),
        ),
        context_need_proposals=(
            ContextNeedProposal(
                kind=ContextNeedKind.OBJECT_IDENTITY,
                question="Which VRRP instances and VRIDs correspond to the report?",
                purpose="identify the actual protocol instances",
                related_object_hints=("Core_SW_01", "Core_SW_02", "Vlanif120"),
                related_symptom_indices=(0,),
            ),
        ),
        rationale="VRRP dual-master reported on Vlanif120",
    )


# ------------------------------------------------------------------ contracts


def test_candidate_domain_needs_a_reason_and_a_symptom() -> None:
    with pytest.raises(ValidationError, match="rationale"):
        CandidateDomainProposal(
            domain=CandidateDomain.L2_CONNECTIVITY,
            rationale="",
            related_symptom_indices=(0,),
        )
    with pytest.raises(ValidationError, match="related_symptom_indices"):
        CandidateDomainProposal(
            domain=CandidateDomain.L2_CONNECTIVITY,
            rationale="L2 conditions matter here",
            related_symptom_indices=(),
        )


def test_candidate_domain_rejects_bad_indices() -> None:
    with pytest.raises(ValidationError, match="non-negative"):
        CandidateDomainProposal(
            domain=CandidateDomain.L2_CONNECTIVITY,
            rationale="negative index is meaningless",
            related_symptom_indices=(-1,),
        )
    with pytest.raises(ValidationError, match="unique"):
        CandidateDomainProposal(
            domain=CandidateDomain.L2_CONNECTIVITY,
            rationale="repeating an index adds no information",
            related_symptom_indices=(0, 0),
        )


def test_scope_prior_rejects_a_duplicate_candidate_domain() -> None:
    proposal = CandidateDomainProposal(
        domain=CandidateDomain.FORWARDING,
        rationale="forwarding behaviour is involved",
        related_symptom_indices=(0,),
    )
    with pytest.raises(ValidationError, match="must not repeat a domain"):
        ScopePrior(candidate_domains=(proposal, proposal))


def test_scope_prior_allows_empty_proposals() -> None:
    prior = ScopePrior()

    assert prior.candidate_domains == ()
    assert prior.context_need_proposals == ()
    assert prior.protocol_domains == ()


def test_prior_carries_no_authorization_or_lifecycle_state() -> None:
    for field in ("readable_devices", "status", "evidence_refs", "readiness"):
        with pytest.raises(ValidationError, match=field):
            ScopePrior.model_validate({field: "x"})
    need = vrrp_prior().context_need_proposals[0]
    # 上下文需求是提议，不是“已解决/待解决”的记录。
    assert not hasattr(need, "status")
    assert not hasattr(need, "evidence_refs")


# --------------------------------------------------------------------- review


def test_review_drops_protocol_domains_without_a_rationale() -> None:
    task = vrrp_task()
    prior = ScopePrior(protocol_domains=("bgp",))

    review = review_scope_prior(prior, goal=task.goal)

    assert review.accepted.protocol_domains == ()
    assert any("no rationale" in note for note in review.notes)


@pytest.mark.parametrize("rationale", ["", "  "])
def test_review_inherits_accepted_candidate_rationale_for_protocols(rationale: str) -> None:
    task = vrrp_task()
    candidate = CandidateDomainProposal(
        domain=CandidateDomain.CONNECTIVITY,
        rationale="The reported symptom requires connectivity checks.",
        related_symptom_indices=(0,),
    )
    prior = ScopePrior(
        protocol_domains=(" BGP ", "bgp"), candidate_domains=(candidate,),
        rationale=rationale,
    )

    review = review_scope_prior(prior, goal=task.goal)
    assert review.accepted.protocol_domains == ("bgp",)
    assert review.accepted.rationale == candidate.rationale
    assert not any("protocol domains dropped" in note for note in review.notes)

    scope = initialize_scope(
        task=task, case_id="case:inherit", known_topology=_VRRP_NODES, prior=prior,
    )
    assert "bgp" in scope.protocol_domains


def test_review_does_not_inherit_rejected_candidate_rationale() -> None:
    task = vrrp_task()
    candidate = CandidateDomainProposal(
        domain=CandidateDomain.CONNECTIVITY, rationale="Invalid symptom reference.",
        related_symptom_indices=(len(task.goal.symptoms),),
    )
    review = review_scope_prior(
        ScopePrior(protocol_domains=("bgp",), candidate_domains=(candidate,)),
        goal=task.goal,
    )
    assert review.accepted.protocol_domains == ()
    assert review.accepted.candidate_domains == ()
    assert any("out of range" in note for note in review.notes)
    assert any("no rationale" in note for note in review.notes)


def test_review_keeps_explicit_rationale() -> None:
    prior = vrrp_prior()
    review = review_scope_prior(prior, goal=vrrp_task().goal)
    assert review.accepted.rationale == prior.rationale
    assert review.accepted.protocol_domains == ("vrrp",)


def test_review_drops_out_of_range_symptom_indices() -> None:
    task = vrrp_task()
    prior = ScopePrior(
        candidate_domains=(
            CandidateDomainProposal(
                domain=CandidateDomain.CONNECTIVITY,
                rationale="points at a symptom that does not exist",
                related_symptom_indices=(3,),
            ),
        ),
        context_need_proposals=(
            ContextNeedProposal(
                kind=ContextNeedKind.PROTOCOL_CONTEXT,
                question="Which instances are involved?",
                purpose="scope the investigation",
                related_symptom_indices=(7,),
            ),
        ),
    )

    review = review_scope_prior(prior, goal=task.goal)

    assert review.accepted.candidate_domains == ()
    assert review.accepted.context_need_proposals == ()
    assert sum("out of range" in note for note in review.notes) == 2


def test_review_dedupes_context_needs_by_question() -> None:
    task = vrrp_task()
    need = ContextNeedProposal(
        kind=ContextNeedKind.LOGICAL_RELATION,
        question="What is the relevant L2 relationship?",
        purpose="understand communication dependencies",
        related_symptom_indices=(0,),
    )
    rephrased = ContextNeedProposal(
        kind=ContextNeedKind.LOGICAL_RELATION,
        question="  what is the relevant l2 relationship?  ",
        purpose="same question, different spacing",
        related_symptom_indices=(0,),
    )

    review = review_scope_prior(
        ScopePrior(context_need_proposals=(need, rephrased)), goal=task.goal
    )

    assert review.accepted.context_need_proposals == (need,)
    assert any("duplicate question" in note for note in review.notes)


def test_context_need_without_an_object_identity_is_accepted() -> None:
    task = vrrp_task()
    need = ContextNeedProposal(
        kind=ContextNeedKind.OBJECT_IDENTITY,
        question="Which VRRP instances correspond to the reported dual-master?",
        purpose="identify the actual protocol instances before investigating them",
        related_symptom_indices=(0,),
    )

    review = review_scope_prior(
        ScopePrior(context_need_proposals=(need,)), goal=task.goal
    )

    assert review.accepted.context_need_proposals == (need,)
    assert need.related_object_hints == ()


# ---------------------------------------------------------------------- scope


def test_initial_scope_records_proposals_as_unverified_directions() -> None:
    task = vrrp_task()
    prior = vrrp_prior()

    scope = initialize_scope(
        task=task, case_id="case:vrrp", known_topology=_VRRP_NODES, prior=prior
    )

    # 提议原样保存为调查方向，不是假设，也没有被标成已验证。
    # 候选域：Agent 提议的领域与内置播种（T07）重合，保留 Agent 的理由与顺序。
    assert scope.candidate_domains == prior.candidate_domains
    # 需求快照是两条来源的并集：内置播种的问句与 Agent 的问句不同，两条都在。
    assert set(prior.context_need_proposals) <= set(scope.context_need_seeds)
    assert len(scope.context_need_seeds) > len(prior.context_need_proposals)
    assert "vrrp" in scope.protocol_domains
    assert scope.readiness.value == "READY"
    # 状态空间里没有“已验证”这种取值：候选域不构成诊断结论。
    assert {domain.value for domain in CandidateDomain} >= {"L2_CONNECTIVITY"}
    assert not any(
        word in scope.rationale for word in ("VERIFIED", "confirmed", "root cause is")
    )


def test_reviewed_protocol_target_precedes_the_generic_symptom_seed() -> None:
    draft = draft_interpretation("Destination 10.10.10.10 is unreachable from CLIENT.")
    task = TaskContract(
        question=draft.question, goal=draft.require_goal().goal,
        readable_devices={"CLIENT", "ROUTER"},
    )
    need = ContextNeedProposal(
        kind=ContextNeedKind.LOGICAL_RELATION, question="Which BGP peers does ROUTER have?",
        purpose="Identify the routing adjacency nearest the source host.",
        related_object_hints=("ROUTER",), related_symptom_indices=(0,),
        answer_target=NeedAnswerTarget.BGP_PEER_LEAD,
    )
    prior = ScopePrior(
        observation_targets=("ROUTER",), protocol_domains=("bgp",),
        rationale="The observation point uses ROUTER for inter-network forwarding.",
        context_need_proposals=(need,),
    )
    scope = initialize_scope(
        task=task, case_id="case:directed", known_topology=task.readable_devices, prior=prior,
    )
    assert scope.context_need_seeds[0] == need
    assert any(item.answer_target == NeedAnswerTarget.BGP_PEER_LEAD
               and "CLIENT" in item.related_object_hints for item in scope.context_need_seeds[1:])


def test_prior_does_not_widen_the_authorized_footprint() -> None:
    task = vrrp_task()
    prior = ScopePrior(
        observation_targets=("AGG_SW_01",),
        candidate_domains=(
            CandidateDomainProposal(
                domain=CandidateDomain.CONNECTIVITY,
                rationale="the agent also wants to look at the aggregation switch",
                related_symptom_indices=(0,),
            ),
        ),
        rationale="agent suspects the aggregation layer",
    )

    scope = initialize_scope(
        task=task, case_id="case:vrrp", known_topology=_VRRP_NODES, prior=prior
    )

    # 症状本身指向两台核心交换机，它们仍在可读集合内；AGG_SW_01 未获授权。
    assert "AGG_SW_01" not in scope.observation_targets
    assert "AGG_SW_01" in scope.frontier_targets
    assert task.can_read("AGG_SW_01") is False


def test_presentation_marks_proposals_as_open_questions() -> None:
    task = vrrp_task()
    scope = initialize_scope(
        task=task, case_id="case:vrrp", known_topology=_VRRP_NODES, prior=vrrp_prior()
    )

    rendered = render_task_initialization(task=task, scope=scope)

    assert "[VRRP_DUAL_MASTER]" in rendered
    assert "candidate-domains (unverified investigation directions):" in rendered
    assert "FIRST_HOP_REDUNDANCY (symptoms: 0)" in rendered
    assert "context-need-seeds (initial proposals, not yet tracked):" in rendered
    assert "OBJECT_IDENTITY (symptoms: 0)" in rendered
