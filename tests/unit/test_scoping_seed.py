r"""T07：无 Agent 时的最小确定性 $\Phi_0$ / $N_0$ 播种。

这些测试钉住五件事：

1. **有生产者**：不注入 Scoping Agent，符合条件的症状也能让 `CaseContext` 拿到
   带来源的初始需求；
2. **不越界**：内置播种只给调查方向与开放问题，不给设备足迹、不给协议域、
   不给任何 TRUE/FALSE；
3. **不发明诊断流程**：`ROUTE_ABSENCE` / `NEIGHBORSHIP_FAILURE` /
   `INTERFACE_DOWN`（P1）只得到“候选机制领域 + 开放问题”，协议域、设备与
   命题仍不会出现——给这些症状设方向不等于写死“症状 → 固定诊断流程”；
4. **不退化**：绑定不上可读设备时保持空足迹，绝不放开成“全部可读设备”；
5. **可合并**：Agent 可以增补方向，但不能抹掉系统的最小合法需求，也不能借
   内置播种的理由为自己的协议域背书。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from anthill.case.context import initial_case_context, seed_context_needs
from anthill.case.interpretation import classify_symptom_type, draft_interpretation
from anthill.case.scoping import initialize_scope
from anthill.case.scoping_seed import (
    PRIOR_PROVENANCE,
    SEED_PROVENANCE,
    combine_scope_priors,
    merge_scope_priors,
    operator_scope_prior,
    seed_initial_scoping,
)
from anthill.contracts.case import DiagnosisGoal, ReportedSymptom, TaskContract
from anthill.contracts.context import ContextNeedStatus
from anthill.contracts.scopes import (
    CandidateDomain,
    CandidateDomainProposal,
    ContextNeedKind,
    ContextNeedProposal,
    InvestigationScope,
    NeedAnswerTarget,
    ScopePrior,
    ScopeReadiness,
)
from anthill.network.capabilities import containerlab_capabilities

_EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
_NODES = ("CE", "ISP", "CORE_SW_01", "CORE_SW_02", "AGG_SW_01")


def task_for(description: str, *, hints: tuple[str, ...], readable: tuple[str, ...] = ("CE",)):
    """按自然语言症状构造任务契约：症状类型走真实的确定性分类器。"""
    symptom = ReportedSymptom(
        symptom_id="symptom-1",
        description=description,
        object_hints=hints,
        symptom_type=classify_symptom_type(description),
    )
    return TaskContract(
        question=description,
        goal=DiagnosisGoal(symptoms=(symptom,)),
        readable_devices=frozenset(readable),
        scope_seeds=hints,
    )


def scope_for(task: TaskContract, *, prior: ScopePrior | None = None) -> InvestigationScope:
    return initialize_scope(
        task=task, case_id="case:seed", known_topology=_NODES, prior=prior
    )


# ------------------------------------------------------------ builtin seeding


def test_reachability_symptom_seeds_two_directions_and_one_context_need() -> None:
    task = task_for("Destination 10.9.9.9 is unreachable from CE.", hints=("CE",))

    seeded = seed_initial_scoping(task)

    assert seeded is not None
    assert [proposal.domain for proposal in seeded.candidate_domains] == [
        CandidateDomain.CONNECTIVITY,
        CandidateDomain.FORWARDING,
    ]
    (need,) = seeded.context_need_proposals
    assert need.kind is ContextNeedKind.PROTOCOL_CONTEXT
    assert "which routing or forwarding context" in need.question.casefold()
    assert need.related_symptom_indices == (0,)
    assert need.related_object_hints == ("CE",)
    # 播种不给设备足迹、不给协议域、不给故障归因：它只说“查哪类机制、缺什么上下文”。
    assert seeded.observation_targets == ()
    assert seeded.fault_search_targets == ()
    assert seeded.protocol_domains == ()


def test_vrrp_symptom_seeds_redundancy_and_l2_directions() -> None:
    task = task_for(
        "Vlanif120 reports a VRRP dual-master between Core_SW_01 and Core_SW_02.",
        hints=("Core_SW_01", "Core_SW_02"),
        readable=("CORE_SW_01", "CORE_SW_02"),
    )

    seeded = seed_initial_scoping(task)

    assert seeded is not None
    assert [proposal.domain for proposal in seeded.candidate_domains] == [
        CandidateDomain.FIRST_HOP_REDUNDANCY,
        CandidateDomain.L2_CONNECTIVITY,
    ]
    kinds = [proposal.kind for proposal in seeded.context_need_proposals]
    assert kinds == [ContextNeedKind.OBJECT_IDENTITY, ContextNeedKind.LOGICAL_RELATION]


@pytest.mark.parametrize(
    "description",
    [
        "The route table on CE says no matching route for 10.9.9.9.",
        "The BGP session on CE towards ISP keeps flapping.",
        "Interface Vlanif120 on CE is down.",
    ],
)
def test_extended_symptom_types_seed_directions_but_never_facts(description: str) -> None:
    r"""P1：这三类症状进入播种，但只给方向与开放问题，不给协议域 / 设备 / 命题。

    分别落到 `ROUTE_ABSENCE`、`NEIGHBORSHIP_FAILURE`、`INTERFACE_DOWN`。给它们
    方向模板不等于把“症状 → 固定诊断流程”写死：没有协议域、没有设备足迹、
    没有回答目标、没有任何 TRUE/FALSE，只是把自己不知道的机制层与缺口显式记下。
    """
    task = task_for(description, hints=("CE",))

    assert task.goal.symptoms[0].symptom_type.value != "REACHABILITY_FAILURE"
    seeded = seed_initial_scoping(task)
    assert seeded is not None
    # 只有方向与开放问题：没有设备、没有协议域、没有故障归因。
    assert seeded.observation_targets == ()
    assert seeded.fault_search_targets == ()
    assert seeded.protocol_domains == ()
    assert seeded.candidate_domains
    assert seeded.context_need_proposals
    # 开放问题没有精确回答目标（没有被编程成“可裁决读取”），也没有任何命题。
    assert all(
        proposal.answer_target is None
        for proposal in seeded.context_need_proposals
    )
    assert all(
        proposal.kind is ContextNeedKind.OBJECT_IDENTITY
        or proposal.kind is ContextNeedKind.PROTOCOL_CONTEXT
        for proposal in seeded.context_need_proposals
    )


def test_unclassified_symptom_records_only_an_object_identity_gap() -> None:
    task = task_for("Something is wrong on the network.", hints=())

    seeded = seed_initial_scoping(task)

    assert seeded is not None
    # 无法归类时不猜机制领域，只把“不知道要查谁”记录成一条缺口。
    assert seeded.candidate_domains == ()
    (need,) = seeded.context_need_proposals
    assert need.kind is ContextNeedKind.OBJECT_IDENTITY
    assert need.related_object_hints == ()


# -------------------------------------------------------------- into rho_0/N_0


def test_seeded_proposals_become_pending_needs_with_a_source() -> None:
    task = task_for("Destination 10.9.9.9 is unreachable from CE.", hints=("CE",))
    scope = scope_for(task)

    context = initial_case_context(case_id=scope.case_id, scope=scope)

    (need,) = context.needs
    assert need.status is ContextNeedStatus.PENDING
    assert need.kind is ContextNeedKind.PROTOCOL_CONTEXT
    assert need.source_refs == (f"{scope.scope_id}#context-need[0]",)
    assert {proposal.domain for proposal in scope.candidate_domains} == {
        CandidateDomain.CONNECTIVITY,
        CandidateDomain.FORWARDING,
    }
    # 来源标记写进范围理由：没有新增枚举或状态模型，但能审计到“谁提的”。
    assert f"{SEED_PROVENANCE}: 2 candidate domain(s) and 1 context need(s)" in scope.rationale
    assert PRIOR_PROVENANCE not in scope.rationale


def test_replaying_the_same_snapshot_does_not_add_needs_or_bump_revision() -> None:
    task = task_for("Destination 10.9.9.9 is unreachable from CE.", hints=("CE",))
    scope = scope_for(task)
    context = initial_case_context(case_id=scope.case_id, scope=scope)

    again = seed_context_needs(context, scope)

    assert again.added == ()
    assert again.skipped == (context.needs[0].need_id,)
    # 幂等：没有新内容就不产生新版本，也不新涨 `case_context.revision`。
    assert again.context is context
    assert again.context.revision == context.revision


def test_seeding_never_widens_the_observation_footprint() -> None:
    r"""绑定不上可读设备时保持空足迹，而不是退回“全部可读设备”。"""
    task = task_for(
        "Destination 10.9.9.9 is unreachable from an unknown switch.",
        hints=("UNKNOWN_SW",),
    )
    scope = scope_for(task)

    assert scope.observation_targets == frozenset()
    assert scope.readiness is ScopeReadiness.DISCOVERY_REQUIRED
    # 方向仍然被播种：不知道查谁，不代表不知道该查哪类机制。
    assert {proposal.domain for proposal in scope.candidate_domains} == {
        CandidateDomain.CONNECTIVITY,
        CandidateDomain.FORWARDING,
    }
    assert len(scope.context_need_seeds) == 1


def test_a_ready_scope_may_have_no_protocol_domain() -> None:
    r"""$\Pi$ 为空是合法认知状态：播种不从症状标签反推协议。"""
    task = task_for("Destination 10.9.9.9 is unreachable from CE.", hints=("CE",))
    scope = scope_for(task)

    assert scope.readiness is ScopeReadiness.READY
    assert scope.protocol_domains == frozenset()
    assert scope.observation_targets == frozenset({"CE"})


# ------------------------------------------------------------------- merging


def vrrp_prior(**changes: object) -> ScopePrior:
    values: dict[str, object] = {
        "observation_targets": ("CORE_SW_01",),
        "candidate_domains": (
            CandidateDomainProposal(
                domain=CandidateDomain.FIRST_HOP_REDUNDANCY,
                rationale="the agent reads the report as a VRRP role conflict",
                related_symptom_indices=(0,),
            ),
            CandidateDomainProposal(
                domain=CandidateDomain.ROUTING_POLICY,
                rationale="the backup router may filter what it relays",
                related_symptom_indices=(0,),
            ),
        ),
        "context_need_proposals": (
            ContextNeedProposal(
                kind=ContextNeedKind.LOGICAL_RELATION,
                question="Which logical path connects the two cores?",
                purpose="locate the redundant pair",
                related_object_hints=("Core_SW_01", "Core_SW_02"),
                related_symptom_indices=(0,),
            ),
        ),
        "rationale": "the operator wording points at VRRP roles",
    }
    values.update(changes)
    return ScopePrior.model_validate(values)


def test_agent_proposals_are_added_but_never_erase_the_seed() -> None:
    task = task_for(
        "Vlanif120 reports a VRRP dual-master between Core_SW_01 and Core_SW_02.",
        hints=("Core_SW_01", "Core_SW_02"),
        readable=("CORE_SW_01", "CORE_SW_02"),
    )
    scope = scope_for(task, prior=vrrp_prior())

    domains = {proposal.domain for proposal in scope.candidate_domains}
    # 内置的两个方向都还在，Agent 新增的 ROUTING_POLICY 也进来了。
    assert domains == {
        CandidateDomain.FIRST_HOP_REDUNDANCY,
        CandidateDomain.L2_CONNECTIVITY,
        CandidateDomain.ROUTING_POLICY,
    }
    # 同一领域保留 Agent 的理由：被保留的是方向，不是文案。
    hop = next(
        proposal
        for proposal in scope.candidate_domains
        if proposal.domain is CandidateDomain.FIRST_HOP_REDUNDANCY
    )
    assert hop.rationale == "the agent reads the report as a VRRP role conflict"
    # 需求是并集：内置两条（对象身份、逻辑关系）+ Agent 一条（问句不同）。
    assert len(scope.context_need_seeds) == 3
    assert f"{SEED_PROVENANCE}:" in scope.rationale
    assert f"{PRIOR_PROVENANCE}: 2 candidate domain(s) and 1 context need(s)" in scope.rationale


def test_a_duplicate_question_keeps_the_builtin_version() -> None:
    r"""Agent 用同一条问题再说一遍不算增补：去重后仍是内置那条。"""
    task = task_for(
        "Vlanif120 reports a VRRP dual-master between Core_SW_01 and Core_SW_02.",
        hints=("Core_SW_01",),
        readable=("CORE_SW_01",),
    )
    seeded = seed_initial_scoping(task)
    assert seeded is not None
    duplicate = seeded.context_need_proposals[0]

    merged = merge_scope_priors(
        seeded, ScopePrior(context_need_proposals=(duplicate,), rationale="same question")
    )

    assert merged is not None
    questions = [proposal.question for proposal in merged.context_need_proposals]
    assert questions.count(duplicate.question) == 2
    scope = scope_for(task, prior=ScopePrior(context_need_proposals=(duplicate,)))
    # 核定阶段就按 (kind, question) 去重：快照里仍是内置的两条，而不是三条。
    assert len(scope.context_need_seeds) == 2
    assert "duplicate question" in scope.rationale
    context = initial_case_context(case_id=scope.case_id, scope=scope)
    assert len(context.needs) == 2


def test_agent_rationale_stays_the_only_justification_for_protocol_domains() -> None:
    r"""内置播种的标记不能给“没有理由的协议域”背书。

    合并时 `rationale` 只取 Agent 的，所以没有理由的协议域仍会被核定拒绝。
    """
    task = task_for("Destination 10.9.9.9 is unreachable from CE.", hints=("CE",))
    prior = ScopePrior(protocol_domains=("bgp",), rationale="")

    scope = scope_for(task, prior=prior)

    assert scope.protocol_domains == frozenset()
    assert "no rationale explains why they relate" in scope.rationale
    # 内置候选域的理由不能被写成支持这条被拒绝协议提议的外部理由。
    assert "; scope prior:" not in scope.rationale


def test_rejected_candidate_does_not_justify_protocol_after_seeding() -> None:
    task = task_for("Destination 10.9.9.9 is unreachable from CE.", hints=("CE",))
    prior = ScopePrior(
        protocol_domains=("bgp",),
        candidate_domains=(CandidateDomainProposal(
            domain=CandidateDomain.CONNECTIVITY,
            rationale="Candidate points to a nonexistent symptom.",
            related_symptom_indices=(1,),
        ),),
    )

    scope = scope_for(task, prior=prior)

    assert "bgp" not in scope.protocol_domains
    assert "out of range" in scope.rationale
    assert "no rationale explains why they relate" in scope.rationale
    assert "; scope prior:" not in scope.rationale


def test_an_intent_assumption_about_nat_does_not_become_a_direction_or_a_read() -> None:
    r"""报告里的“不部署 NAT”是设计意图，不是症状涉及的机制。

    它既不该变成候选机制领域，也不该引出任何 NAT 读取：能力注册表里根本没有
    这类操作，播种也不允许凭文本编出一个方向。
    """
    payload = json.loads((_EXAMPLES / "vrrp_dual_master.json").read_text(encoding="utf-8"))
    interpretation = draft_interpretation(payload["task"]["question"]).require_goal()
    task = TaskContract(
        question=interpretation.question,
        goal=interpretation.goal,
        readable_devices=frozenset({"CORE_SW_01", "CORE_SW_02"}),
    )

    scope = scope_for(task)

    assert all("nat" != domain for domain in scope.protocol_domains)
    assert all("NAT" not in proposal.domain.value for proposal in scope.candidate_domains)
    assert all(
        "nat" not in proposal.question.casefold() for proposal in scope.context_need_seeds
    )
    # 注册表里也没有任何 NAT 读取：没有操作就无法被规划，更不可能被授权。
    # 这里逐个列出已安装操作（而不是只断言“不含 NAT”），避免新操作悄悄混进来。
    # LLDP / VRRP 已注册（Part-3）、IP RIB/FIB 已注册（Pilot-B），都没有 NAT 相关能力。
    assert containerlab_capabilities().operations == {
        "READ_BGP_ROUTE",
        "READ_IP_ROUTE",
        "READ_BGP_PEER_STATUS",
        "READ_BGP_PEER",
        "READ_DEVICE_CONFIG",
        "READ_LLDP_NEIGHBORS",
        "READ_VRRP_STATUS",
    }


# --------------------------------------- 协议域已知时的条件化播种


def _peer_leads(proposals) -> list[ContextNeedProposal]:
    return [
        proposal
        for proposal in proposals
        if proposal.answer_target is NeedAnswerTarget.BGP_PEER_LEAD
    ]


def test_an_accepted_bgp_domain_seeds_one_peer_lead_for_the_named_device() -> None:
    r"""协议域已确立时补一条**精确**的邻居发现需求，而不是模糊的“看看 BGP”。"""
    task = task_for("Destination 10.9.9.9 is unreachable from CE.", hints=("CE",))

    seeded = seed_initial_scoping(task, accepted_protocol_domains=("bgp",))

    assert seeded is not None
    (lead,) = _peer_leads(seeded.context_need_proposals)
    assert lead.kind is ContextNeedKind.LOGICAL_RELATION
    assert lead.related_object_hints == ("CE",)
    assert "CE" in lead.question
    # 目的里写清边界：不声称会话 Established，也不声称这条线索解释症状。
    assert "not claim the session is established" in lead.purpose
    # 没有确定性判据的协议上下文需求仍在：它不能被这条需求替代。
    assert any(
        proposal.kind is ContextNeedKind.PROTOCOL_CONTEXT
        for proposal in seeded.context_need_proposals
    )


def test_without_an_accepted_domain_nothing_is_seeded_for_bgp() -> None:
    r"""播种不从问句关键词反推协议：没有已确立的协议域就只有症状级需求。"""
    task = task_for("Destination 10.9.9.9 is unreachable from CE.", hints=("CE",))

    seeded = seed_initial_scoping(task)

    assert seeded is not None
    assert _peer_leads(seeded.context_need_proposals) == []


def test_an_unrelated_accepted_domain_does_not_seed_bgp() -> None:
    task = task_for("Destination 10.9.9.9 is unreachable from CE.", hints=("CE",))

    seeded = seed_initial_scoping(task, accepted_protocol_domains=("ospf",))

    assert seeded is not None
    assert _peer_leads(seeded.context_need_proposals) == []


def test_a_peer_lead_needs_a_bindable_device() -> None:
    r"""只有地址线索时不为“所有可读设备”播种：没有对象就没有这次读取。"""
    task = task_for("Destination 10.9.9.9 is unreachable from CE.", hints=("10.9.9.9",))

    seeded = seed_initial_scoping(task, accepted_protocol_domains=("bgp",))

    assert seeded is not None
    assert _peer_leads(seeded.context_need_proposals) == []


def test_operator_protocol_hint_reaches_the_scope_through_review() -> None:
    r"""操作者的提示和 Agent 提议走同一条核定通路，并真的带来一条可裁决需求。"""
    task = task_for("Destination 10.9.9.9 is unreachable from CE.", hints=("CE",))
    prior = operator_scope_prior((" BGP ", "bgp"), rationale="operator asked for bgp")

    scope = scope_for(task, prior=prior)

    assert scope.protocol_domains == frozenset({"bgp"})
    (lead,) = _peer_leads(scope.context_need_seeds)
    assert lead.related_object_hints == ("CE",)
    assert f"{PRIOR_PROVENANCE}:" in scope.rationale


def test_operator_protocol_hint_without_a_reason_is_dropped() -> None:
    r"""没有理由的协议域与猜测无异：核定阶段丢弃，不留半条方向。"""
    task = task_for("Destination 10.9.9.9 is unreachable from CE.", hints=("CE",))
    prior = operator_scope_prior(("bgp",), rationale="")

    scope = scope_for(task, prior=prior)

    assert scope.protocol_domains == frozenset()
    assert _peer_leads(scope.context_need_seeds) == []
    assert "dropped" in scope.rationale


def test_operator_and_agent_domains_are_unioned_before_review() -> None:
    operator = operator_scope_prior(("bgp",), rationale="operator asked for bgp")
    agent = ScopePrior(
        protocol_domains=("ospf",),
        context_need_proposals=(
            ContextNeedProposal(
                kind=ContextNeedKind.OBJECT_IDENTITY,
                question="Which device runs OSPF?",
                purpose="locate the ospf speaker",
                related_object_hints=("CE",),
                related_symptom_indices=(0,),
            ),
        ),
        rationale="the agent reads the report as an ospf adjacency problem",
    )

    merged = combine_scope_priors(operator, agent)

    assert merged is not None
    assert merged.protocol_domains == ("bgp", "ospf")
    # 理由也拼接：任一方都不能“借”另一方的理由过关。
    assert "operator asked for bgp" in merged.rationale
    assert "ospf adjacency" in merged.rationale
