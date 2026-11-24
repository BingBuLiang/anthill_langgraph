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

1. **只覆盖规则能可靠识别的症状标签**（`REACHABILITY_FAILURE`、
   `VRRP_DUAL_MASTER`、`ROUTE_ABSENCE`、`NEIGHBORSHIP_FAILURE`、
   `INTERFACE_DOWN`）。标签 → 方向只给**机制领域与开放问题**，绝不给协议域、
   设备足迹或任何 TRUE/FALSE；更细微的语义判断仍归 Agent。
2. **不从故障类别倒推协议**：`output_spec.allowed_fault_reasons` 是答案空间，
   不是网络事实。播种也不设置 `protocol_domains`——协议域只能来自
   `infer_protocol_domains` 的文本证据（见 `anthill.case.interpretation`）。
3. **不生成命题**：产出的是调查方向与开放问题，既没有 TRUE/FALSE，也没有
   Evidence 引用，更没有工具操作。能不能查、查到什么，仍由能力、授权与预算决定。

**症状标签不够时：协议域已知才补一条精确发现需求**

症状标签只能说出“缺哪类上下文”。`REACHABILITY_FAILURE` 播出的
`PROTOCOL_CONTEXT` 没有确定性回答判据，因此它在规划阶段就停在
`NO_DETERMINISTIC_NEED`——协议域（$\Pi_t$）补上了，却没有一条**可裁决**的需求
去用它。

当协议域**已经由合法来源确立**（原文、操作者显式提示、经 Host 核定的 Agent 提议）
且症状属于不可达时，本模块为**每台可绑定设备**补一条精确需求：

```text
LOGICAL_RELATION + answer_target=BGP_PEER_LEAD
question: Which BGP peers does CE report as routing context ...?
```

四个保护条件：

1. **协议域只能来自已经接受的调查方向**——不从需求问句的关键词反推；
2. **对象必须可绑定**——设备必须同时出现在症状对象线索与可读集合里，
   否则不会因为“用户说了 bgp”就去扫描所有可读设备；
3. **只由对应关系类型回答**——`BGP_PEER_LEAD` 的判据固定为
   `BGP_PEER_ON_DEVICE`，一条 VRRP 绑定或普通连通性报告不能顶替；
4. **发现不等于验证**——它只寻找邻居对象线索，既不断言邻居 `Established`，
   也不断言该邻居解释了不可达。

**来源分界**

内置播种与外部提议在合并前保留来源标记（`DETERMINISTIC_SEED` /
`SCOPE_PRIOR`），两者随后**走同一个** `review_scope_prior()`：Agent 可以补充
方向，但不能抹掉系统提供的最小合法需求——合并时内置项在前，重复项保留内置版本。

**与 `anthill.diagnosis.scoping` 的分工**

Agent 侧负责陌生症状、语义歧义与跨域扩展；本模块只处理“规则已经能可靠识别”的
两类标签，因此它永远不应该压过 Agent 的合理判断。
"""

from __future__ import annotations

from collections.abc import Collection

from anthill.case.interpretation import normalize_device_name
from anthill.contracts.case import ReportedSymptom, SymptomType, TaskContract
from anthill.contracts.scopes import (
    CandidateDomain,
    CandidateDomainProposal,
    ContextNeedKind,
    ContextNeedProposal,
    NeedAnswerTarget,
    ScopePrior,
)
from anthill.knowledge import candidate_domains_for, discovery_templates_for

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
    SymptomType.ROUTE_ABSENCE: (
        (
            ContextNeedKind.PROTOCOL_CONTEXT,
            "In which routing table or protocol view is the reported route missing, and "
            "on which device?",
            "a missing route could be absent from many views; naming the view and device "
            "precedes any device-level read",
        ),
    ),
    SymptomType.NEIGHBORSHIP_FAILURE: (
        (
            ContextNeedKind.PROTOCOL_CONTEXT,
            "Which protocol adjacency does the report say failed, and on which device?",
            "the report names a failing adjacency but no protocol and no exact object; "
            "the question keeps the scope from degrading to every readable device",
        ),
    ),
    SymptomType.INTERFACE_DOWN: (
        (
            ContextNeedKind.OBJECT_IDENTITY,
            "Which interface (device and name) does the report say is down?",
            "the report names no exact interface object; instance identity is needed "
            "before any interface-state read",
        ),
    ),
}
r"""症状标签 → 仍然缺失的上下文（kind, 开放问句, 目的）。

问句必须是可调查的问题，不能把疑似原因写成前提；`UNCLASSIFIED` 只产生一条对象
身份缺口，用来把“不知道要查谁”显式记录下来。
"""

# 协议域已确立时的精确发现需求不再在本模块内维护第二份映射：
# 需求模板由 `anthill.knowledge.protocols`（`discovery_templates_for`）按
# (symptom_type, protocol) 供给，`_protocol_domain_needs` 只做“哪些协议、哪些
# 症状、哪些可绑定设备”的选择，避免“知识模型里改、播种层忘记改”的漂移。


def seed_initial_scoping(
    task: TaskContract,
    *,
    accepted_protocol_domains: Collection[str] = (),
    bindable_devices: Collection[str] | None = None,
) -> ScopePrior | None:
    r"""由症状标签构造最小范围提议；没有任何可播内容时返回 `None`。

    返回 `None` 与返回空 `ScopePrior` 含义不同：前者表示“本次没有任何内置播种”，
    调用方不应因此制造一个空的候选快照；后者才会被当作“提议了但内容为空”。

    Args:
        task: 已核定的任务契约；只读取 `goal.symptoms` 的标签与对象线索。
        accepted_protocol_domains: **已经核定**的协议域 $\Pi_t$（原文推断、
            操作者提示或经 Host 审定的 Agent 提议）。为空表示没有确立协议域，
            此时不会产生任何协议级发现需求——不从问句关键词反推协议。
        bindable_devices: 可绑定的设备集合；省略时退化为任务的可读设备。
            协议级需求只为“症状提到了它、且它可读”的设备生成。

    Returns:
        只含候选机制领域与上下文需求的提议，不含设备候选、协议域与故障归因候选。
    """
    domains = {
        domain.strip().casefold()
        for domain in accepted_protocol_domains
        if domain.strip()
    }
    devices = _bindable_device_set(task, bindable_devices)
    domain_symptoms: dict[CandidateDomain, list[int]] = {}
    domain_rationales: dict[CandidateDomain, list[str]] = {}
    need_symptoms: dict[tuple[ContextNeedKind, str], list[int]] = {}
    need_hints: dict[tuple[ContextNeedKind, str], list[str]] = {}
    need_bodies: dict[
        tuple[ContextNeedKind, str],
        tuple[ContextNeedKind, str, str, NeedAnswerTarget | None],
    ] = {}
    for index, symptom in enumerate(task.goal.symptoms):
        for domain, rationale in _SYMPTOM_DOMAINS.get(symptom.symptom_type, ()):
            domain_symptoms.setdefault(domain, []).append(index)
            rationales = domain_rationales.setdefault(domain, [])
            if rationale not in rationales:
                rationales.append(rationale)
        for kind, question, purpose in _SYMPTOM_NEEDS.get(symptom.symptom_type, ()):
            # 去重键与 `CaseContext` 保持一致：(kind, 规范化问句)。
            key = (kind, _normalize(question))
            need_bodies.setdefault(key, (kind, question, purpose, None))
            need_symptoms.setdefault(key, []).append(index)
            hints = need_hints.setdefault(key, [])
            hints.extend(hint for hint in symptom.object_hints if hint not in hints)
        for tuned in _protocol_domain_needs(symptom, devices, domains):
            kind, question, purpose, target, device = tuned
            key = (kind, _normalize(question))
            need_bodies.setdefault(key, (kind, question, purpose, target))
            need_symptoms.setdefault(key, []).append(index)
            hints = need_hints.setdefault(key, [])
            if device not in hints:
                hints.append(device)
    # 协议域已确立时，把它携带的候选机制方向也播种进 $\Phi$（方向，不是结论）。
    # 协议域来自合法来源（文本证据推断 / 操作者提示 / 经核定的 Agent 提议），
    # 因此可以据此提议“值得查哪类机制”；不据此断言任何故障。
    if domains:
        all_symptom_indices = tuple(range(len(task.goal.symptoms)))
        for protocol in sorted(domains):
            for domain, rationale in candidate_domains_for(protocol):
                if domain not in domain_symptoms:
                    domain_symptoms[domain] = list(all_symptom_indices)
                rationales = domain_rationales.setdefault(domain, [])
                if rationale not in rationales:
                    rationales.append(rationale)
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
                answer_target=target,
            )
            for key, (kind, question, purpose, target) in need_bodies.items()
            for indices in (need_symptoms[key],)
        ),
    )


def _protocol_domain_needs(
    symptom: ReportedSymptom, devices: frozenset[str], domains: set[str]
) -> tuple[tuple[ContextNeedKind, str, str, NeedAnswerTarget | None, str], ...]:
    r"""协议域已知时，为**每台可绑定设备**按协议知识模板生成发现需求。

    三条门槛在生成阶段就检查，而不是留给后面“读到再判断”：

    - 协议域必须在 `domains` 里（已由合法来源确立）；
    - 需求模板必须匹配当前症状标签（模板按 `symptom_type` 声明）；
    - 设备必须同时出现在症状对象线索与可绑定集合里。

    模板来自 `anthill.knowledge` 的协议知识模型（`discovery_templates_for`），
    这里只负责“哪些协议、哪些症状、哪些设备”的选择，不复制需求内容。

    返回空元组表示“这次不补播”，而不是“补播了但内容为空”。
    """
    matched: list[tuple[ContextNeedKind, str, str, NeedAnswerTarget | None, str]] = []
    for protocol in sorted(domains):
        for template in discovery_templates_for(protocol):
            if template.symptom_type is not symptom.symptom_type:
                continue
            for device in _symptom_devices(symptom, devices):
                matched.append(
                    (
                        template.kind,
                        template.question_template.format(device=device),
                        template.purpose,
                        template.answer_target,
                        device,
                    )
                )
    return tuple(matched)


def _symptom_devices(
    symptom: ReportedSymptom, devices: frozenset[str]
) -> tuple[str, ...]:
    r"""症状对象线索里可绑定的设备，保持首次出现顺序且不重复。"""
    found: list[str] = []
    for hint in symptom.object_hints:
        device = normalize_device_name(hint)
        if device in devices and device not in found:
            found.append(device)
    return tuple(found)


def _bindable_device_set(
    task: TaskContract, bindable_devices: Collection[str] | None
) -> frozenset[str]:
    r"""可绑定设备集合。

    省略 `bindable_devices` 时退化为“任务允许读取的设备”：调用方（初始化范围）
    会传入已经与可信拓扑求交的集合，纯函数调用则用可读集合做同样的保守判断。
    """
    source = bindable_devices if bindable_devices is not None else task.readable_devices
    return frozenset(
        normalize_device_name(device)
        for device in source
        if device.strip() and (bindable_devices is not None or task.can_read(device))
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
        context_need_proposals=(
            *seeded.context_need_proposals,
            *proposed.context_need_proposals,
        ),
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
    return (
        f"{len(seeded.candidate_domains)} candidate domain(s) and "
        f"{len(seeded.context_need_proposals)} context need(s) from symptom types"
    )


def describe_prior(proposed: ScopePrior) -> str:
    r"""生成写进范围 `rationale` 的一行外部提议说明（数量而非内容）。"""
    return (
        f"{len(proposed.candidate_domains)} candidate domain(s) and "
        f"{len(proposed.context_need_proposals)} context need(s) proposed"
    )


def _normalize(question: str) -> str:
    """与 `CaseContext` 的去重键保持一致：去首尾空白后按 `casefold` 比较。"""
    return question.strip().casefold()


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
