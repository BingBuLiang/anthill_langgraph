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
- `protocol_domains`：症状与上下文涉及的协议 / 功能域；**可以为空**，
  因为“不知道涉及哪个协议”是合法认知状态，$\omega$ 的故障类别不能反推协议；
- `frontier_targets`：用户提到、但当前不在足迹内的已知设备（例如未获读取授权）；
- `candidate_domains` / `context_need_seeds`：经 Host 核定的机制领域与上下文需求
  提议快照；它们只说明“值得查哪里、还缺什么上下文”，没有身份与生命周期状态
  （需求状态由 `anthill.case.context` 的 `CaseContext` 持有）；
- `rationale`：为什么是这个范围。

**Agent 的提议先核定再使用**

`ScopePrior` 不是范围：设备要绑定拓扑并与 `CanRead` 求交，症状下标要检查是否
越界，协议域要能说明任务相关性（见 `anthill.case.scoping_prior`）。
核定通过也只代表“可以作为调查方向”，不代表故障成立。

**绑定不上就留空，不退化成“全部可读设备”**

若种子与候选设备一个也落不进可读集合，旧实现会把足迹放宽成全部可读设备，
并在 `rationale` 里记一句“已降级”。这是把一个**未知**的调查对象伪装成
**已知**的授权集合：后续每条设备级结论都建立在“反正都能读”的假设上，
而用户从未说过这些设备与当前症状有关。

现在这种情况返回空足迹，并标记

\[
\sigma_{\rho}=\mathrm{DISCOVERY\_REQUIRED},
\]

表示“诊断目标合法，还缺可定位的对象”。空足迹的 `admits()` 对任何目标都返回
`False`：既不会成为读取设备的旁路，也不会让系统在没有对象的情况下假装能验证。

**本模块不做的事**

- 不发现拓扑：`known_topology` 只提供“哪些设备真实存在”，没有链路信息；
- 不生成 Claim、Hypothesis 或 VerificationGoal；
- 不授予任何读取权限：`observation_targets` 是“要看哪里”，不是“允许读什么”；
- 不定义“什么算对象线索”：种子、设备名规范化与协议域推断属于任务解释
  （`anthill.case.interpretation`），本模块只消费它们的结果。

**与 `anthill.diagnosis.scoping` 的分工**

两者名字相近但层次不同：本模块是 Host 侧的 $\rho_t$ 构造（把已核定的
$g,\eta,\pi$ 变成范围，并随诊断扩域）；`anthill.diagnosis.scoping` 是 Agent 侧的
任务解释补齐（端口、缺口判定、合并规则），不碰范围，也不碰授权。
"""

from __future__ import annotations

from collections.abc import Collection, Sequence

from anthill.case.interpretation import (
    extract_seeds,
    infer_protocol_domains,
    normalize_device_name,
)
from anthill.case.policies.fault_targets import fault_search_targets
from anthill.case.scoping_prior import review_scope_prior
from anthill.contracts.case import TaskContract
from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.contracts.scopes import (
    InvestigationScope,
    InvestigationTarget,
    ScopeExpansionRequest,
    ScopePrior,
    ScopeReadiness,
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
    5. 从 $g,\eta$ 推断协议域（可以为空），并把未能纳入足迹的已知设备记入 frontier。

    协议域为空**不影响**就绪状态：只要足迹里有可读设备，范围就是 `READY`。
    “知道查哪台设备、不知道涉及哪个协议”是合法的中间状态，由 General Diagnosis
    在配置与邻接信息上继续识别协议。

    若症状提到的设备都不在可读集合内，**不**退化为全部可读设备：返回足迹为空、
    状态为 `DISCOVERY_REQUIRED` 的范围，并在 `readiness_detail` 里写明缺什么。
    这种情况下任何设备级目标都 `admits()` 失败，读取授权不受影响但不会被误用。

    Args:
        task: 已核定的任务契约 $K^{\mathrm{core}}$。
        case_id: 所属 Case。
        known_topology: 可信节点清单（只有设备名，没有链路）。
        scope_id: 范围标识；默认 `scope:<case_id>:0`。
        prior: Scoping Agent 的候选范围提示。它只能补充“看起来相关的设备”，
            不能授予读取权限：不在 `readable_devices` 里的候选只会进入 frontier。

    Returns:
        修订号为 0 的调查范围；足迹可能为空（`DISCOVERY_REQUIRED`）。

    Raises:
        ContractViolation: 没有任何可读设备，无法建立任何调查范围。
    """
    topology = frozenset(
        normalize_device_name(device) for device in known_topology if device.strip()
    )
    # 提议先经过 Host 核定：越界的症状下标、没有理由的协议域、重复的需求都在这里挡掉。
    # 核定结果仍是提议，不是范围，也不是授权。
    review = review_scope_prior(prior, goal=task.goal) if prior is not None else None
    reviewed = review.accepted if review is not None else None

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
    if reviewed is not None:
        for hint in reviewed.observation_targets:
            device = normalize_device_name(hint)
            if device in topology and device not in prior_devices:
                prior_devices.append(device)

    readable = {device for device in task.readable_devices if task.can_read(device)}
    if not readable:
        raise ContractViolation("no readable device is available to initialize a scope")

    candidates = [*seed_devices, *(d for d in prior_devices if d not in seed_devices)]
    observation = {device for device in candidates if device in readable}
    rationale = "initial symptom-driven scope"
    readiness = ScopeReadiness.READY
    readiness_detail = ""
    if not observation:
        # 绑定不上任何可读设备：保持空足迹，而不是放宽成“全部可读设备”。
        readiness = ScopeReadiness.DISCOVERY_REQUIRED
        readiness_detail = (
            "no reported object could be bound to a readable device; object or context "
            "discovery must resolve a target before device-level verification"
        )
        rationale = (
            "symptoms and reported context name no readable device; the scope stays empty "
            "instead of degrading to the full authorized read set"
        )

    fault_targets = fault_search_targets(task, observation)
    if reviewed is not None and reviewed.fault_search_targets:
        prior_fault = {
            normalize_device_name(hint)
            for hint in reviewed.fault_search_targets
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
    )
    if reviewed is not None and reviewed.protocol_domains:
        domains = domains | set(reviewed.protocol_domains)
        rationale += f"; scoping agent prior: {reviewed.rationale or 'no rationale given'}"
    if review is not None:
        rationale += "".join(f"; {note}" for note in review.notes)

    candidate_domains = reviewed.candidate_domains if reviewed is not None else ()
    context_need_seeds = reviewed.context_need_proposals if reviewed is not None else ()

    frontier = (*seed_devices, *(d for d in prior_devices if d not in seed_devices))
    return InvestigationScope(
        scope_id=scope_id or f"scope:{case_id}:0",
        case_id=case_id,
        revision=0,
        targets=(),
        observation_targets=frozenset(observation),
        fault_search_targets=fault_targets,
        protocol_domains=frozenset(domains),
        candidate_domains=candidate_domains,
        context_need_seeds=context_need_seeds,
        frontier_targets=frozenset(
            device for device in frontier if device not in observation
        ),
        rationale=rationale,
        readiness=readiness,
        readiness_detail=readiness_detail,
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
        新的范围记录：足迹等于目标设备，故障范围、协议域、候选机制领域与
        上下文需求快照沿用活动范围（需求的生命周期不随范围变化）。

    Raises:
        ContractViolation: 精确目标为空，或活动范围尚未就绪（`SCOPE_NOT_READY`）。
        PermissionDenied: 目标不在活动范围内（设备级或精确级）。
    """
    if not targets:
        raise ContractViolation("a grant requires at least one exact target")
    if not active_scope.ready:
        # 非就绪范围（DISCOVERY_REQUIRED / BLOCKED）没有合法的调查对象：
        # 即使足迹非空，也不得凭“看着像”签发精确目标。
        raise ContractViolation(
            f"SCOPE_NOT_READY: {active_scope.readiness.value}; exact targets need a ready "
            f"scope ({active_scope.readiness_detail})"
        )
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
        candidate_domains=active_scope.candidate_domains,
        context_need_seeds=active_scope.context_need_seeds,
        frontier_targets=active_scope.frontier_targets - devices,
        rationale=rationale,
        readiness=ScopeReadiness.READY,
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

    扩域也是空范围的出口：原范围若是 `DISCOVERY_REQUIRED`，请求通过后新版本
    变为 `READY`，因为此时终于有了可定位的对象。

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
        candidate_domains=current_scope.candidate_domains,
        context_need_seeds=current_scope.context_need_seeds,
        frontier_targets=current_scope.frontier_targets - proposed,
        rationale=request.rationale,
        # 扩域请求必须至少给出一个目标，因此新版本一定有可调查对象。
        readiness=ScopeReadiness.READY,
        task_contract_revision=current_scope.task_contract_revision,
    )
