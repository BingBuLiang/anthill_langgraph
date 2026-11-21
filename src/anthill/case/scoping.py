r"""L1 Scoping：由 $g,\eta,\pi$ 初始化并演化调查范围 $\rho_t$。

**顺序要求（本模块存在的理由）**

\[
\rho_0=\operatorname{InitializeScope}(g,\eta,\pi,\widehat T_0),
\qquad
\rho_{t+1}=\operatorname{ReviseScope}(\rho_t,\Delta\mathcal E,\mathcal U_t,\pi).
\]

初始化**不依赖**预设的 Claim Plan。旧实现的 `_initial_scope()` 先读 Claim 的
`target` 再决定“应该调查哪里”，只有在操作者已经写好验证计划时才能工作；
一旦用户只提交自然语言 Question，初始化就失去了依据。本模块把顺序倒回来：
先有诊断目标与报告上下文，才有调查范围；先有范围，General Diagnosis 才能提假设。

**$\rho_0$ 里放什么**

- `observation_targets`：症状与报告上下文指向、且当前有权读取的设备；
- `fault_search_targets`：上面这些设备中允许作为故障归因的部分（扣除 $E$）；
- `protocol_domains`：症状与上下文涉及的协议 / 功能域；
- `frontier_targets`：用户提到、但当前不在足迹内的已知设备（例如未获读取授权）；
- `rationale`：为什么是这个范围。

**本模块不做的事**

- 不发现拓扑：`known_topology` 只提供“哪些设备真实存在”，没有链路信息；
- 不生成 Claim、Hypothesis 或 VerificationGoal；
- 不授予任何读取权限：`observation_targets` 是“要看哪里”，不是“允许读什么”。
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Sequence

from anthill.case.interpretation import object_hints
from anthill.case.policies.fault_targets import fault_search_targets
from anthill.contracts.case import DiagnosisGoal, OutputSpec, ReportedContextItem, TaskContract
from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.contracts.scopes import (
    InvestigationScope,
    InvestigationTarget,
    ScopeExpansionRequest,
    ScopePrior,
)

# 协议域关键词：只用于给 General Diagnosis 一个起点，不是能力声明。
_DOMAIN_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "bgp",
        (
            "bgp",
            "route-advertisement",
            "export-policy",
            "import-policy",
            "route-selection",
            "loc-rib",
            "adj-rib",
        ),
    ),
    ("ospf", ("ospf",)),
    ("vrrp", ("vrrp", "dual-master", "dual master", "virtual router", "双主")),
    ("vlan", ("vlan", "vlanif", "trunk")),
    ("l2", ("stp", "lacp", "eth-trunk", "port-channel", "链路聚合")),
    ("mpls", ("mpls", "ldp", "vpnv4")),
    ("nat", ("nat", "地址转换")),
    ("acl", ("acl", "访问控制")),
    ("routing-policy", ("route-policy", "route-map", "路由策略")),
    ("forwarding", ("forwarding", "fib", "转发表")),
)


def normalize_device_name(hint: str) -> str:
    r"""把对象线索规范化成设备标识候选。

    只做保守变换：去空白、去标点、空格转下划线、转大写。它不保证该名字是设备：
    `Core_SW_02` 可能是设备，`Vlanif120` 只是接口，`10.10.10.10` 只是地址。
    是否真的是设备，由 `known_topology` 决定。
    """
    cleaned = hint.strip().strip(".,;:()[]'\"")
    return re.sub(r"\s+", "_", cleaned).upper()


def extract_seeds(
    *, goal: DiagnosisGoal, reported_context: Iterable[ReportedContextItem]
) -> tuple[str, ...]:
    r"""$S_0=\operatorname{ExtractSeeds}(g,\eta)$。

    种子是**派生结果**，不是独立事实来源：它只由症状的对象线索与报告上下文生成，
    因此不会与 $g,\eta$ 互相矛盾。顺序保留首次出现次序，可作为探索优先级。
    """
    seeds: list[str] = []
    for symptom in goal.symptoms:
        seeds.extend(symptom.object_hints)
    for item in reported_context:
        seeds.extend(object_hints(item.statement))
    unique: list[str] = []
    for seed in seeds:
        if seed and seed not in unique:
            unique.append(seed)
    return tuple(unique)


def infer_protocol_domains(
    *,
    goal: DiagnosisGoal,
    reported_context: Iterable[ReportedContextItem],
    output_spec: OutputSpec | None = None,
) -> frozenset[str]:
    r"""从症状、上下文与输出规格推断相关协议 / 功能域。

    这些域只是“值得先看哪里”的提示：$\Pi$ 既不是能力声明，也不授权任何查询。
    """
    parts = [symptom.description for symptom in goal.symptoms]
    parts.extend(item.statement for item in reported_context)
    if output_spec is not None:
        parts.extend(output_spec.allowed_fault_reasons)
        parts.extend(output_spec.fields)
    haystack = " ".join(parts).casefold()
    return frozenset(
        domain
        for domain, keywords in _DOMAIN_KEYWORDS
        if any(keyword in haystack for keyword in keywords)
    )


def initialize_scope(
    *,
    task: TaskContract,
    case_id: str,
    known_topology: Collection[str],
    scope_id: str | None = None,
    prior: ScopePrior | None = None,
) -> InvestigationScope:
    r"""建立初始调查范围 $\rho_0$。

    步骤：

    1. 从 $g,\eta$ 提取种子 $S_0$；
    2. 把种子（以及 Scoping Agent 的候选设备）绑定到已知拓扑中的设备；
    3. 与 $R\setminus D_{\mathrm{read}}$ 求交，得到观察足迹；
    4. 扣除 $E$，得到允许故障归因的设备；
    5. 推断协议域，并把未能纳入足迹的已知设备记入 frontier。

    若症状提到的设备都不在可读集合内，足迹退化为全部可读设备，并在
    `rationale` 中记录这次降级；此时不能声称“范围由症状精确确定”。

    Args:
        task: 已核定的任务契约 $K^{\mathrm{core}}$。
        case_id: 所属 Case。
        known_topology: 可信节点清单（只有设备名，没有链路）。
        scope_id: 范围标识；默认 `scope:<case_id>:0`。
        prior: Scoping Agent 的候选范围提示。它只能补充“看起来相关的设备”，
            不能授予读取权限：不在 `readable_devices` 里的候选只会进入 frontier。

    Returns:
        修订号为 0 的调查范围；足迹非空。

    Raises:
        ContractViolation: 没有可读设备，无法建立非空足迹。
    """
    topology = frozenset(
        normalize_device_name(device) for device in known_topology if device.strip()
    )
    # 种子由任务解释阶段一次性写入契约；只有手工构造的契约才需要现算。
    seeds = task.scope_seeds or extract_seeds(
        goal=task.goal, reported_context=task.reported_context
    )

    seed_devices: list[str] = []
    for seed in seeds:
        device = normalize_device_name(seed)
        if device in topology and device not in seed_devices:
            seed_devices.append(device)

    prior_devices: list[str] = []
    if prior is not None:
        for hint in prior.observation_targets:
            device = normalize_device_name(hint)
            if device in topology and device not in prior_devices:
                prior_devices.append(device)

    readable = {device for device in task.readable_devices if task.can_read(device)}
    if not readable:
        raise ContractViolation("no readable device is available to initialize a scope")

    candidates = [*seed_devices, *(d for d in prior_devices if d not in seed_devices)]
    observation = {device for device in candidates if device in readable}
    rationale = "initial symptom-driven scope"
    if not observation:
        observation = set(readable)
        rationale = (
            "symptoms name no readable device; the initial scope degrades to the full "
            "authorized read set"
        )

    fault_targets = fault_search_targets(task, observation)
    if prior is not None and prior.fault_search_targets:
        prior_fault = {
            normalize_device_name(hint)
            for hint in prior.fault_search_targets
            if hint.strip()
        }
        narrowed = fault_targets & prior_fault
        if narrowed:
            fault_targets = narrowed
        else:
            rationale += "; scoping agent fault prior dropped (outside readable footprint)"

    domains = infer_protocol_domains(
        goal=task.goal,
        reported_context=task.reported_context,
        output_spec=task.output_spec,
    )
    if prior is not None and prior.protocol_domains:
        domains = domains | {
            domain.strip().casefold() for domain in prior.protocol_domains if domain.strip()
        }
        rationale += f"; scoping agent prior: {prior.rationale or 'no rationale given'}"

    frontier = (*seed_devices, *(d for d in prior_devices if d not in seed_devices))
    return InvestigationScope(
        scope_id=scope_id or f"scope:{case_id}:0",
        case_id=case_id,
        revision=0,
        targets=(),
        observation_targets=frozenset(observation),
        fault_search_targets=fault_targets,
        protocol_domains=frozenset(domains),
        frontier_targets=frozenset(
            device for device in frontier if device not in observation
        ),
        rationale=rationale,
        task_contract_revision=task.revision,
    )


def grant_exact_targets(
    active_scope: InvestigationScope,
    targets: Sequence[InvestigationTarget],
    *,
    scope_id: str,
    rationale: str,
) -> InvestigationScope:
    r"""在活动范围内为一次委派收窄出精确目标。

    这是 Host 签发 Assignment 时使用的**收窄**操作，不是 Scoping：
    它不扩大 $\rho_t$，只把“要看哪里”细化成“这一次查哪些精确目标”。

    Args:
        active_scope: 当前活动范围 $\rho_t$。
        targets: 本次委派允许的精确目标；必须非空。
        scope_id: 收窄后范围的标识。
        rationale: 为什么授予这些目标。

    Returns:
        新的范围记录：足迹等于目标设备，故障范围与协议域沿用活动范围。

    Raises:
        ContractViolation: 精确目标为空。
        PermissionDenied: 目标不在活动范围内（设备级或精确级）。
    """
    if not targets:
        raise ContractViolation("a grant requires at least one exact target")
    outside = sorted(
        {target.device for target in targets if not active_scope.admits(target)}
    )
    if outside:
        raise PermissionDenied(
            "OUTSIDE_AUTHORIZED_SCOPE: targets are outside the active scope: "
            + ", ".join(outside)
        )
    devices = frozenset(target.device for target in targets)
    return InvestigationScope(
        scope_id=scope_id,
        case_id=active_scope.case_id,
        revision=active_scope.revision,
        targets=tuple(targets),
        path_refs=active_scope.path_refs,
        observation_targets=devices,
        fault_search_targets=active_scope.fault_search_targets & devices,
        protocol_domains=active_scope.protocol_domains,
        frontier_targets=active_scope.frontier_targets - devices,
        rationale=rationale,
        task_contract_revision=active_scope.task_contract_revision,
    )


def revise_scope(
    current_scope: InvestigationScope,
    request: ScopeExpansionRequest,
    *,
    task: TaskContract,
) -> InvestigationScope:
    r"""处理一次扩域请求，返回新版本 $\rho_{t+1}$。

    规则：

    1. 只能扩大到 `CanRead` 的设备；未授权设备一律拒绝：

       \[
       \operatorname{Target}(q)\in R\setminus D_{\mathrm{read}}.
       \]

    2. 必须有依赖理由；没有理由的扩域会让搜索空间无界增长；
    3. 生成新版本而不是修改旧版本：`revision` 加一，旧记录保持可审计；
    4. 只扩大足迹。若原范围已枚举精确目标，则同时并入请求的精确目标；
       否则保持“设备级足迹”，精确授权仍由 Assignment 签发。

    Raises:
        PermissionDenied: 请求跨 Case、超出可读授权。
        ContractViolation: 引用不匹配或缺少扩域理由。
    """
    if request.case_id != current_scope.case_id:
        raise PermissionDenied("SCOPE_CASE_MISMATCH")
    if request.current_scope_ref != current_scope.scope_id:
        raise ContractViolation("SCOPE_REFERENCE_MISMATCH")
    if not request.rationale.strip():
        raise ContractViolation("UNJUSTIFIED_SCOPE_EXPANSION")

    proposed = {target.device for target in request.proposed_targets}
    unauthorized = sorted(device for device in proposed if not task.can_read(device))
    if unauthorized:
        raise PermissionDenied(
            "OUTSIDE_AUTHORIZED_SCOPE: " + ", ".join(unauthorized)
        )

    observation = current_scope.observation_targets | proposed
    targets = current_scope.targets
    if targets:
        targets = tuple(dict.fromkeys((*targets, *request.proposed_targets)))

    return InvestigationScope(
        scope_id=current_scope.scope_id,
        case_id=current_scope.case_id,
        revision=current_scope.revision + 1,
        targets=targets,
        path_refs=current_scope.path_refs,
        observation_targets=frozenset(observation),
        fault_search_targets=current_scope.fault_search_targets
        | fault_search_targets(task, proposed),
        protocol_domains=current_scope.protocol_domains,
        frontier_targets=current_scope.frontier_targets - proposed,
        rationale=request.rationale,
        task_contract_revision=current_scope.task_contract_revision,
    )
