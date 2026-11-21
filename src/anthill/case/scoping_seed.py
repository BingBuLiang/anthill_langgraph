r"""L1 内置播种：没有 Scoping Agent 时的最小 $\Phi_0$ / $N_0$。

**为什么需要它**

在此之前，初始范围的候选机制领域与上下文需求只有一条来源：

```text
ScopingAgent -> ScopePrior -> review_scope_prior -> rho_0
```

不注入 Agent 时这条链根本不会发生，`CaseContext` 因此恒为空集合，
`application` 随后因“没有未决需求”跳过整条发现通路：系统能解释问题、能核定
授权、能建立范围，却一个问题都不会去查。

**内置播种是 fallback，不是工作流引擎**

本模块只把**已经在 `SymptomType` 里稳定的症状标签**翻译成“最低限度的调查方向”
与“还缺什么上下文”：

\[
\text{symptom\_type}\ \longmapsto\ (\Delta\Phi_{\mathrm{seed}},
\Delta N_{\mathrm{seed}}),
\qquad
\Delta\Phi_{\mathrm{seed}}\neq\mathcal H_t .
\]

三点刻意限制：

1. **只覆盖两条主线症状**（`REACHABILITY_FAILURE`、`VRRP_DUAL_MASTER`）。
   `ROUTE_ABSENCE`、`NEIGHBORSHIP_FAILURE`、`INTERFACE_DOWN` 目前没有内置映射：
   给它们编规则等于凭空发明“症状 → 固定诊断流程”，这类语义判断仍归 Agent。
2. **不从故障类别倒推协议**：`output_spec.allowed_fault_reasons` 是答案空间，
   不是网络事实。播种也不设置 `protocol_domains`——协议域只能来自
   `infer_protocol_domains` 的文本证据（见 `anthill.case.interpretation`）。
3. **不生成命题**：产出的是调查方向与开放问题，既没有 TRUE/FALSE，也没有
   Evidence 引用，更没有工具操作。能不能查、查到什么，仍由能力、授权与预算决定。

**来源分界**

内置播种与 Agent 提议在合并前保留来源标记（`DETERMINISTIC_SEED` /
`AGENT_PROPOSED`），两者随后**走同一个** `review_scope_prior()`：Agent 可以补充
方向，但不能抹掉系统提供的最小合法需求——合并时内置项在前，重复项保留内置版本。

**与 `anthill.diagnosis.scoping` 的分工**

Agent 侧负责陌生症状、语义歧义与跨域扩展；本模块只处理“规则已经能可靠识别”的
两类标签，因此它永远不应该压过 Agent 的合理判断。
"""

from __future__ import annotations

from anthill.contracts.case import SymptomType, TaskContract
from anthill.contracts.scopes import (
    CandidateDomain,
    CandidateDomainProposal,
    ContextNeedKind,
    ContextNeedProposal,
    ScopePrior,
)

SEED_PROVENANCE = "DETERMINISTIC_SEED"
r"""内置播种的来源标记；写进范围 `rationale` 供审计，不新增枚举与状态模型。"""

AGENT_PROVENANCE = "AGENT_PROPOSED"
r"""Scoping Agent 提议的来源标记；与 `SEED_PROVENANCE` 成对使用。"""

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
}
r"""症状标签 → 值得优先调查的机制领域。取值停在 `CandidateDomain` 这一层。"""

_SYMPTOM_NEEDS: dict[SymptomType, tuple[tuple[ContextNeedKind, str, str], ...]] = {
    SymptomType.REACHABILITY_FAILURE: (
        (
            ContextNeedKind.PROTOCOL_CONTEXT,
            "Which routing or forwarding context carries the traffic the report says is "
            "unreachable?",
            "narrow an unreachability report to one protocol or forwarding context before "
            "any device-level read; the report itself names no protocol",
        ),
    ),
    SymptomType.VRRP_DUAL_MASTER: (
        (
            ContextNeedKind.OBJECT_IDENTITY,
            "Which VRRP instances (device, interface and VRID) does the reported "
            "dual-master involve?",
            "the instance identity is unknown, so no instance state may be read yet",
        ),
        (
            ContextNeedKind.LOGICAL_RELATION,
            "Which logical path (VRF, VLAN or adjacency) connects the routers that should "
            "hold master and backup roles?",
            "locate the redundant pair and the path between them before reading any "
            "instance state",
        ),
    ),
    SymptomType.UNCLASSIFIED: (
        (
            ContextNeedKind.OBJECT_IDENTITY,
            "Which device or object does the reported anomaly refer to?",
            "the report could not be classified and names no identifiable object; "
            "recording the gap keeps the scope from degrading to every readable device",
        ),
    ),
}
r"""症状标签 → 仍然缺失的上下文（kind, 开放问句, 目的）。

问句必须是可调查的问题，不能把疑似原因写成前提；`UNCLASSIFIED` 只产生一条对象
身份缺口，用来把“不知道要查谁”显式记录下来。
"""


def seed_initial_scoping(task: TaskContract) -> ScopePrior | None:
    r"""由症状标签构造最小范围提议；没有任何可播内容时返回 `None`。

    返回 `None` 与返回空 `ScopePrior` 含义不同：前者表示“本次没有任何内置播种”，
    调用方不应因此制造一个空的候选快照；后者才会被当作“提议了但内容为空”。

    Args:
        task: 已核定的任务契约；只读取 `goal.symptoms` 的标签与对象线索。

    Returns:
        只含候选机制领域与上下文需求的提议，不含设备候选、协议域与故障归因候选。
    """
    domain_symptoms: dict[CandidateDomain, list[int]] = {}
    domain_rationales: dict[CandidateDomain, list[str]] = {}
    need_symptoms: dict[tuple[ContextNeedKind, str], list[int]] = {}
    need_hints: dict[tuple[ContextNeedKind, str], list[str]] = {}
    need_bodies: dict[tuple[ContextNeedKind, str], tuple[ContextNeedKind, str, str]] = {}
    for index, symptom in enumerate(task.goal.symptoms):
        for domain, rationale in _SYMPTOM_DOMAINS.get(symptom.symptom_type, ()):
            domain_symptoms.setdefault(domain, []).append(index)
            rationales = domain_rationales.setdefault(domain, [])
            if rationale not in rationales:
                rationales.append(rationale)
        for kind, question, purpose in _SYMPTOM_NEEDS.get(symptom.symptom_type, ()):
            # 去重键与 `CaseContext` 保持一致：(kind, 规范化问句)。
            key = (kind, _normalize(question))
            need_bodies.setdefault(key, (kind, question, purpose))
            need_symptoms.setdefault(key, []).append(index)
            hints = need_hints.setdefault(key, [])
            hints.extend(hint for hint in symptom.object_hints if hint not in hints)
    if not domain_symptoms and not need_bodies:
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
        context_need_proposals=tuple(
            ContextNeedProposal(
                kind=kind,
                question=question,
                purpose=purpose,
                related_object_hints=tuple(need_hints[key]),
                related_symptom_indices=tuple(sorted(set(indices))),
            )
            for key, (kind, question, purpose) in need_bodies.items()
            for indices in (need_symptoms[key],)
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
    4. **`rationale` 只取 Agent 的**：`review_scope_prior()` 用这段文字判断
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
        context_need_proposals=(
            *seeded.context_need_proposals,
            *proposed.context_need_proposals,
        ),
        rationale=proposed.rationale,
    )


def describe_seed(seeded: ScopePrior) -> str:
    r"""生成写进范围 `rationale` 的一行来源说明（数量而非内容）。"""
    return (
        f"{len(seeded.candidate_domains)} candidate domain(s) and "
        f"{len(seeded.context_need_proposals)} context need(s) from symptom types"
    )


def describe_agent(proposed: ScopePrior) -> str:
    r"""生成写进范围 `rationale` 的一行 Agent 提议说明（数量而非内容）。"""
    return (
        f"{len(proposed.candidate_domains)} candidate domain(s) and "
        f"{len(proposed.context_need_proposals)} context need(s) proposed"
    )


def _normalize(question: str) -> str:
    """与 `CaseContext` 的去重键保持一致：去首尾空白后按 `casefold` 比较。"""
    return question.strip().casefold()


__all__ = [
    "AGENT_PROVENANCE",
    "SEED_PROVENANCE",
    "describe_agent",
    "describe_seed",
    "merge_scope_priors",
    "seed_initial_scoping",
]
