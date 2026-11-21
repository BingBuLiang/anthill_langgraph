r"""Need-to-Action Planning：把未决需求翻译成受约束的发现方向。

**三步，一个都不省**

```text
ContextNeed ──① 是否已经被回答？──► DiscoveryPlan(ALREADY_ANSWERED)
     │
     ├──② 哪项已注册能力提供这类观测？──► NO_SUPPORTED_CAPABILITY / NO_DETERMINISTIC_NEED
     │
     └──③ 参数补齐了？目标被准入？──► OPTIONS_AVAILABLE / MISSING_* / OUT_OF_SCOPE / UNAUTHORIZED
```

**为什么不直接生成一条查询**

需求里通常只有对象线索（`"CE"`、`"Vlanif120"`），而一次合法查询需要设备、作用域
与操作参数同时确定。直接从文本拼命令会同时犯三种错误：把模糊身份当成具体对象、
用默认值代替未声明的维度、为缺失参数猜一个值。本模块把这三件事都显式化：

- 设备身份只从**已确认**的来源（设备目录、已有关系端点）里取；取不到就留缺口；
- 设备与作用域之外的参数（例如 BGP 前缀、邻居地址）**一律不猜**，只列入
  `unbound_parameters`；
- 目标必须同时满足“在足迹内”与“在可读授权内”，空范围不会因为“需要发现”
  而被放开成“可以读任何设备”。

**这一层不做的事**

- 不发起查询、不预留预算、不构造 `ReadRequest`（Host Admission 属于 P3-B）；
- 不把 `NO_SUPPORTED_CAPABILITY` 解释成“没有这种信息”：它只说“当前没有注册能力”；
- 由发现运行时根据规划、准入与进展提交 `ContextNeed.status`；
- 不从关系视图推断新需求，也不改范围。

**能力声明为先**

匹配只读 `ReadCapability.discovery_intents` 与 `required_parameters`。一项能力若没有
声明可发现性，就永远不会被用来发现——`READ_BGP_ROUTE` 正是如此：它需要精确前缀，
是检验工具，不是发现工具。
"""

from __future__ import annotations

from anthill.case.inventory import AttestedInventory
from anthill.case.need_evaluation import (
    NeedEvaluationContext,
    evaluate_context_need,
    resolve_answer_requirement,
)
from anthill.contracts.case import TaskContract
from anthill.contracts.context import ContextNeed, ContextNeedKind
from anthill.contracts.discovery import (
    DiscoveryCandidate,
    DiscoveryIntent,
    DiscoveryPlan,
    DiscoveryPlanStatus,
)
from anthill.contracts.errors import ContractViolation
from anthill.contracts.scopes import InvestigationScope
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.network.capabilities import CapabilityRegistry, ReadCapability
from anthill.network.context import NetworkContextView

_NEED_INTENTS: dict[ContextNeedKind, frozenset[DiscoveryIntent]] = {
    ContextNeedKind.OBJECT_IDENTITY: frozenset({DiscoveryIntent.OBJECT_INVENTORY}),
    ContextNeedKind.PHYSICAL_ADJACENCY: frozenset({DiscoveryIntent.ADJACENCY_LISTING}),
    ContextNeedKind.LOGICAL_RELATION: frozenset(
        {DiscoveryIntent.LOGICAL_BINDING_LISTING}
    ),
    ContextNeedKind.CONFIG_DEPENDENCY: frozenset(
        {DiscoveryIntent.CONFIG_REFERENCE_LISTING}
    ),
    ContextNeedKind.PROTOCOL_CONTEXT: frozenset(
        {DiscoveryIntent.PROTOCOL_STATE_LISTING}
    ),
    ContextNeedKind.INTENT_CLARIFICATION: frozenset(),
}
r"""每类需求需要哪种观测；空集合表示“当前没有能力能提供这类信息”。

`INTENT_CLARIFICATION` 问的是设计意图，任何只读网络能力都答不了：它只能由用户或
配置基线回答，因此这里刻意留空，而不是映射到一个“看起来相关”的协议读取。
"""

_DEVICE_PARAMETER = "device"
r"""设备是唯一可以**从已确认对象身份**补齐的参数；其余参数一律留缺口。"""


def plan_context_discovery(
    need: ContextNeed,
    *,
    network_view: NetworkContextView,
    ledger: InMemoryEvidenceLedger,
    scope: InvestigationScope,
    task: TaskContract,
    capabilities: CapabilityRegistry,
    inventory: AttestedInventory | None = None,
    context: NeedEvaluationContext | None = None,
) -> DiscoveryPlan:
    r"""为一条需求规划发现方向；**只读**，不执行任何查询。

    Args:
        need: 待推进的需求。
        network_view: 当前局部网络关系视图 $\widehat T_t$；用于判断设备身份与
            “是否已经能回答”。
        ledger: 证据账本 $\mathcal E_t$。
        scope: 当前调查范围 $\rho_t$；用于判断目标是否在足迹内。
        task: 冻结的任务契约；用于判断目标是否在可读授权内。
        capabilities: 已注册只读能力集合 $\mathcal C_t$。
        inventory: Host 核定的设备目录；与评估共用同一份材料。
        context: 目标版本；省略表示不指定版本约束。

    Returns:
        规划结果；候选按操作标识排序，便于复现。

    Raises:
        ContractViolation: 需求与范围不属于同一 Case（`SCOPE_CASE_MISMATCH`）；
            需求与视图不属于同一 Case 时由评估抛出 `CASE_MISMATCH`。
    """
    if scope.case_id != need.case_id:
        raise ContractViolation(
            f"SCOPE_CASE_MISMATCH: need {need.need_id} is in {need.case_id}, "
            f"scope is in {scope.case_id}"
        )

    assessment = evaluate_context_need(
        need,
        network_view=network_view,
        ledger=ledger,
        inventory=inventory,
        context=context,
    )
    if assessment.sufficient:
        return DiscoveryPlan(
            need_id=need.need_id,
            case_id=need.case_id,
            status=DiscoveryPlanStatus.ALREADY_ANSWERED,
            detail="current context already answers this need; commit the resolution",
        )

    if resolve_answer_requirement(need) is None:
        return DiscoveryPlan(
            need_id=need.need_id,
            case_id=need.case_id,
            status=DiscoveryPlanStatus.NO_DETERMINISTIC_NEED,
            detail=(
                f"a {need.kind.value} need has no deterministic answer criterion; "
                f"a read-only capability cannot close it ({assessment.reason.value})"
            ),
        )

    intents = _NEED_INTENTS[need.kind]
    matched = [
        capability
        for capability in _all_capabilities(capabilities)
        if capability.discovery_intents & intents
    ]
    if not matched:
        return DiscoveryPlan(
            need_id=need.need_id,
            case_id=need.case_id,
            status=DiscoveryPlanStatus.NO_SUPPORTED_CAPABILITY,
            detail=(
                "no registered capability provides "
                + ", ".join(sorted(intent.value for intent in intents))
                + "; registering one is required, retrying is not"
            ),
        )

    device = _resolve_device(need, inventory, network_view)
    candidates: list[DiscoveryCandidate] = []
    out_of_scope: list[str] = []
    unauthorized: list[str] = []
    for capability in matched:
        blocked_by_scope, blocked_by_policy = False, False
        if device is not None:
            if not task.can_read(device):
                unauthorized.append(f"{capability.operation}({device})")
                blocked_by_policy = True
            elif not scope.ready or not scope.observes(device):
                out_of_scope.append(f"{capability.operation}({device})")
                blocked_by_scope = True
        if blocked_by_scope or blocked_by_policy:
            continue
        candidates.append(_candidate(capability, intents, device))

    candidates.sort(key=lambda candidate: candidate.operation)
    status = _status(candidates, out_of_scope, unauthorized)
    return DiscoveryPlan(
        need_id=need.need_id,
        case_id=need.case_id,
        status=status,
        candidates=tuple(candidates),
        detail=_detail(status, need.kind, device, candidates, out_of_scope, unauthorized),
    )


def _all_capabilities(registry: CapabilityRegistry) -> tuple[ReadCapability, ...]:
    r"""按操作标识排序取出全部能力；排序让规划结果可复现。"""
    return tuple(registry.get(operation) for operation in sorted(registry.operations))


def _resolve_device(
    need: ContextNeed,
    inventory: AttestedInventory | None,
    view: NetworkContextView,
) -> str | None:
    r"""从已确认来源解析目标设备；无法唯一确定时返回 `None`。

    只有两条来源可用：

    1. 设备目录中列出的设备；
    2. 已有关系记录里出现过的设备级身份值。

    线索命中多个设备时不做选择——那说明问题本身没限定对象，猜测会直接导致一次
    针对错误设备的读取。
    """
    hints = {hint.casefold() for hint in need.related_object_hints}
    if not hints:
        return None
    known = _known_devices(inventory, view)
    matched = sorted(device for device in known if device.casefold() in hints)
    return matched[0] if len(matched) == 1 else None


def _known_devices(
    inventory: AttestedInventory | None, view: NetworkContextView
) -> frozenset[str]:
    r"""当前能够唯一标识的设备集合：目录 ∪ 关系端点里出现的设备名。"""
    devices: set[str] = set()
    if inventory is not None:
        devices.update(inventory.devices)
    for relation in view.relations:
        for endpoint in (relation.source_object, relation.target_object):
            value = endpoint.identity.get(_DEVICE_PARAMETER)
            if isinstance(value, str) and value.strip():
                devices.add(value.upper())
    return frozenset(devices)


def _candidate(
    capability: ReadCapability,
    intents: frozenset[DiscoveryIntent],
    device: str | None,
) -> DiscoveryCandidate:
    r"""构造一项候选：只绑定能确认的参数，其余列入缺口。"""
    shared = capability.discovery_intents & intents
    intent = sorted(shared, key=lambda item: item.value)[0]
    bound: dict[str, str] = {}
    unbound: list[str] = []
    for name in capability.required_parameters:
        if name == _DEVICE_PARAMETER and device is not None:
            bound[name] = device
        else:
            unbound.append(name)
    return DiscoveryCandidate(
        operation=capability.operation,
        intent=intent,
        target_device=device,
        bound_parameters=bound,
        unbound_parameters=tuple(unbound),
    )


def _status(
    candidates: list[DiscoveryCandidate],
    out_of_scope: list[str],
    unauthorized: list[str],
) -> DiscoveryPlanStatus:
    r"""选择最能解释“为什么没有可执行候选”的状态。

    优先级按“离可执行有多远”排序：参数齐全 > 授权问题 > 足迹问题 > 身份缺口 >
    其它参数缺口。授权先于足迹，因为改授权要动任务契约，而扩域由 Host 就能决定。
    """
    if any(candidate.actionable for candidate in candidates):
        return DiscoveryPlanStatus.OPTIONS_AVAILABLE
    if unauthorized:
        return DiscoveryPlanStatus.UNAUTHORIZED_TARGET
    if out_of_scope:
        return DiscoveryPlanStatus.OUT_OF_SCOPE_TARGET
    if candidates and all(candidate.target_device is None for candidate in candidates):
        # 设备身份仍是缺口：能力已匹配，但没有确定的对象可以读。
        return DiscoveryPlanStatus.MISSING_OBJECT_IDENTITY
    if candidates:
        return DiscoveryPlanStatus.MISSING_PARAMETERS
    # 没有任何候选、也没有准入记录：能力存在但全部被过滤，按未授权处理。
    return DiscoveryPlanStatus.UNAUTHORIZED_TARGET


def _detail(
    status: DiscoveryPlanStatus,
    kind: ContextNeedKind,
    device: str | None,
    candidates: list[DiscoveryCandidate],
    out_of_scope: list[str],
    unauthorized: list[str],
) -> str:
    if status is DiscoveryPlanStatus.OPTIONS_AVAILABLE:
        return (
            f"{len([item for item in candidates if item.actionable])} actionable "
            f"option(s) for a {kind.value} need on {device}; Host admission still required"
        )
    if status is DiscoveryPlanStatus.UNAUTHORIZED_TARGET:
        return "target outside readable authorization: " + ", ".join(
            sorted(unauthorized) or sorted(out_of_scope)
        )
    if status is DiscoveryPlanStatus.OUT_OF_SCOPE_TARGET:
        return (
            "target outside the current footprint: "
            + ", ".join(sorted(out_of_scope))
            + "; a scope revision is required before any device read"
        )
    if status is DiscoveryPlanStatus.MISSING_OBJECT_IDENTITY:
        return (
            "capability matched but the target device is unknown; "
            "run object discovery before querying"
        )
    unbound = sorted(
        {
            name
            for candidate in candidates
            for name in candidate.unbound_parameters
            if name != _DEVICE_PARAMETER
        }
    )
    return (
        "capability matched but these parameters cannot be filled from current "
        "context: " + ", ".join(unbound)
    )


__all__ = ["plan_context_discovery"]
