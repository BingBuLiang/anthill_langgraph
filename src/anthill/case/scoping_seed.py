"""Seed broad candidate domains from reported symptoms and established protocols."""
from __future__ import annotations

from collections.abc import Collection

from anthill.contracts.case import SymptomType, TaskContract
from anthill.contracts.scopes import (
    CandidateDomain,
    CandidateDomainProposal,
    ScopePrior,
)
from anthill.knowledge import candidate_domains_for

SEED_PROVENANCE = "DETERMINISTIC_SEED"
r"""内置播种的来源标记；写进范围 `rationale` 供审计，不新增枚举与状态模型。"""

PRIOR_PROVENANCE = "SCOPE_PRIOR"
r"""外部提议（操作者提示 / Scoping Agent）的来源标记；与 `SEED_PROVENANCE` 成对使用。

操作者提示也走这条通路，因此标记不写 `AGENT`：审计只关心“这条方向来自外部提议
还是内置规则”，而不是由谁写的。
"""

_SYMPTOM_DOMAINS: dict[SymptomType, tuple[tuple[CandidateDomain, str], ...]] = {
    SymptomType.REACHABILITY_FAILURE: (
        (
            CandidateDomain.CONNECTIVITY,
            "the report only says the destination is unreachable; which mechanism layer "
            "carries the traffic is still unknown, so the broad connectivity domain stays "
            "in scope",
        ),
        (
            CandidateDomain.FORWARDING,
            "unreachability can also happen after a route exists (forwarding plane); this "
            "is a direction to look at, not a finding",
        ),
    ),
    SymptomType.VRRP_DUAL_MASTER: (
        (
            CandidateDomain.FIRST_HOP_REDUNDANCY,
            "a reported dual-master is a first-hop redundancy symptom; the actual instance "
            "roles are unverified",
        ),
        (
            CandidateDomain.L2_CONNECTIVITY,
            "VRRP advertisements travel inside an L2 domain; a split L2 domain can produce "
            "the same symptom without any redundancy misconfiguration",
        ),
    ),
    SymptomType.ROUTE_ABSENCE: (
        (
            CandidateDomain.ROUTE_PROPAGATION,
            "a reported route absence may be a propagation gap (no advertisement, a "
            "redistribution gap or a policy filtering it early); whether the route was "
            "ever produced is unverified",
        ),
        (
            CandidateDomain.ROUTE_SELECTION_INSTALLATION,
            "the prefix may exist in some RIB view yet fail best-path selection or "
            "installation into the table named by the report",
        ),
        (
            CandidateDomain.ROUTING_POLICY,
            "an import/export policy may filter the prefix before it reaches the routing "
            "table; this is a direction to look at, not a finding",
        ),
    ),
    SymptomType.NEIGHBORSHIP_FAILURE: (
        (
            CandidateDomain.CONNECTIVITY,
            "the session to the neighbor may fail because the path to it is unavailable; "
            "the report names no protocol, so the broad connectivity domain stays in scope",
        ),
        (
            CandidateDomain.INTERFACE_STATE,
            "the local interface carrying the session may be down; whether any link is up "
            "is unverified",
        ),
    ),
    SymptomType.INTERFACE_DOWN: (
        (
            CandidateDomain.INTERFACE_STATE,
            "the interface is reported down; the layer-1/link state mechanism behind it is "
            "the direct direction to look at",
        ),
        (
            CandidateDomain.L2_CONNECTIVITY,
            "an interface can read as down because of the L2 domain it belongs to "
            "(VLAN / trunk / link aggregation); this is a direction, not a finding",
        ),
    ),
}
r"""症状标签 → 值得优先调查的机制领域。取值停在 `CandidateDomain` 这一层。"""

def seed_initial_scoping(
    task: TaskContract, *, accepted_protocol_domains: Collection[str] = (),
) -> ScopePrior | None:
    domains = {domain.strip().casefold() for domain in accepted_protocol_domains if domain.strip()}
    domain_symptoms: dict[CandidateDomain, list[int]] = {}
    domain_rationales: dict[CandidateDomain, list[str]] = {}
    for index, symptom in enumerate(task.goal.symptoms):
        for domain, rationale in _SYMPTOM_DOMAINS.get(symptom.symptom_type, ()):
            domain_symptoms.setdefault(domain, []).append(index)
            rationales = domain_rationales.setdefault(domain, [])
            if rationale not in rationales:
                rationales.append(rationale)
    if domains:
        all_symptom_indices = tuple(range(len(task.goal.symptoms)))
        for protocol in sorted(domains):
            for domain, rationale in candidate_domains_for(protocol):
                if domain not in domain_symptoms:
                    domain_symptoms[domain] = list(all_symptom_indices)
                rationales = domain_rationales.setdefault(domain, [])
                if rationale not in rationales:
                    rationales.append(rationale)
    if not domain_symptoms:
        return None
    return ScopePrior(
        candidate_domains=tuple(
            CandidateDomainProposal(
                domain=domain,
                rationale="; ".join(domain_rationales[domain]),
                related_symptom_indices=tuple(sorted(set(indices))),
            )
            for domain, indices in sorted(
                domain_symptoms.items(), key=lambda item: item[0].value
            )
        ),
    )


def merge_scope_priors(
    seeded: ScopePrior | None, proposed: ScopePrior | None
) -> ScopePrior | None:
    r"""把内置播种与 Agent 提议合成一份提议；两者随后走同一套核定。

    **合并规则**

    1. **方向集合是并集**：内置项保证最小合法需求不会被抹掉，Agent 只能增补；
    2. **同一领域保留 Agent 的理由**：方向相同而理由不同时，Agent 的理由更贴合
       原文；被保留的是“方向”，不是文案；
    3. **设备与协议域只来自 Agent**：内置播种不产生设备候选、故障归因候选与协议域，
       因此这三项原样取 Agent 的值；
    4. **`rationale` 只取提议方的**：`review_scope_prior()` 用这段文字判断
       “协议域有没有理由”，把内置标记混进去会让没有理由的协议域蒙混过关。

    Args:
        seeded: 内置播种结果；`None` 表示本次没有播种。
        proposed: Scoping Agent 的提议；`None` 表示没有 Agent 参与。

    Returns:
        合并后的提议；两者都为空时返回 `None`。
    """
    if seeded is None:
        return proposed
    if proposed is None:
        return seeded
    order = [proposal.domain for proposal in seeded.candidate_domains]
    content: dict[CandidateDomain, CandidateDomainProposal] = {
        proposal.domain: proposal for proposal in seeded.candidate_domains
    }
    for proposal in proposed.candidate_domains:
        if proposal.domain not in content:
            order.append(proposal.domain)
        content[proposal.domain] = proposal
    return ScopePrior(
        observation_targets=proposed.observation_targets,
        fault_search_targets=proposed.fault_search_targets,
        protocol_domains=proposed.protocol_domains,
        candidate_domains=tuple(content[domain] for domain in order),
        context_need_proposals=proposed.context_need_proposals,
        rationale=proposed.rationale,
    )


def operator_scope_prior(
    protocol_domains: Collection[str], *, rationale: str
) -> ScopePrior | None:
    r"""把操作者显式指定的协议域包装成一条**待核定**的提议。

    操作者是唯一可以凭“我怀疑是 BGP”就指明方向的人，但这仍然只是方向：

    \[
    \text{operator hint}\ \not\Rightarrow\ \text{protocol fact},
    \qquad
    \text{operator hint}\ \not\Rightarrow\ \text{authorization}.
    \]

    因此它不写进 `TaskContract` 的 $\pi$，也不绕过范围核定——它走与 Agent
    提议相同的 `review_scope_prior()`（非空、规范化、必须能说明任务相关性），
    再由 `initialize_scope()` 决定是否进入 $\rho_0$。

    Args:
        protocol_domains: 操作者给出的协议域；大小写与空白在这里规范化。
        rationale: 为什么先看这些协议；核定要求它非空。

    Returns:
        只含协议域与理由的提议；没有任何协议域时返回 `None`。
    """
    domains = tuple(
        dict.fromkeys(
            domain.strip().casefold()
            for domain in protocol_domains
            if domain.strip()
        )
    )
    if not domains:
        return None
    return ScopePrior(protocol_domains=domains, rationale=rationale)


def combine_scope_priors(
    operator: ScopePrior | None, agent: ScopePrior | None
) -> ScopePrior | None:
    r"""合并操作者提示与 Agent 提议；两者随后一起被核定。

    合并只做集合与序列的拼接，不做语义裁决：

    - 协议域取并集（理由也拼接，任一方都不能“借”另一方的理由过关）；
    - 设备与故障目标按顺序拼接，随后仍由 `initialize_scope()` 与拓扑、`CanRead`
      求交；
    - 候选域与需求按顺序拼接，重复项由 `review_scope_prior()` 统一挡掉。

    Args:
        operator: 操作者的显式提示；`None` 表示没有。
        agent: Scoping Agent 的提议；`None` 表示没有 Agent 参与。

    Returns:
        合并后的提议；两者都为空时返回 `None`。
    """
    if operator is None:
        return agent
    if agent is None:
        return operator
    return ScopePrior(
        observation_targets=(*operator.observation_targets, *agent.observation_targets),
        fault_search_targets=(
            *operator.fault_search_targets,
            *agent.fault_search_targets,
        ),
        protocol_domains=tuple(
            dict.fromkeys((*operator.protocol_domains, *agent.protocol_domains))
        ),
        candidate_domains=(*operator.candidate_domains, *agent.candidate_domains),
        context_need_proposals=(
            *operator.context_need_proposals,
            *agent.context_need_proposals,
        ),
        rationale="; ".join(
            part.strip()
            for part in (operator.rationale, agent.rationale)
            if part.strip()
        ),
    )


def describe_seed(seeded: ScopePrior) -> str:
    r"""生成写进范围 `rationale` 的一行来源说明（数量而非内容）。"""
    return f"{len(seeded.candidate_domains)} candidate domain(s) from symptoms and protocol context"


def describe_prior(proposed: ScopePrior) -> str:
    r"""生成写进范围 `rationale` 的一行外部提议说明（数量而非内容）。"""
    return (
        f"{len(proposed.candidate_domains)} candidate domain(s) and "
        f"{len(proposed.context_need_proposals)} context need(s) proposed"
    )


__all__ = [
    "PRIOR_PROVENANCE",
    "SEED_PROVENANCE",
    "combine_scope_priors",
    "describe_prior",
    "describe_seed",
    "merge_scope_priors",
    "operator_scope_prior",
    "seed_initial_scoping",
]
