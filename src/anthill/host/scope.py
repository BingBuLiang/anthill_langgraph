"""Initialize and revise the authorized investigation footprint."""

from __future__ import annotations

from collections.abc import Callable, Collection, Sequence

from anthill.contracts.context_pack import ContextEpochs
from anthill.contracts.enums import ObservationStatus
from anthill.contracts.network import READ_CLI
from anthill.contracts.observations import ObservationRecord
from anthill.evidence.capture import complete_stdout_digest

from anthill.entrypoints.interpretation import (
    extract_seeds,
    infer_protocol_domains,
    normalize_device_name,
)
from anthill.reasoning.fault_targets import fault_search_targets
from anthill.contracts.case import TaskContract
from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.contracts.scopes import (
    InvestigationScope,
    InvestigationTarget,
    ScopeExpansionRequest,
    ScopeReadiness,
)


def initialize_scope(
    *,
    task: TaskContract,
    case_id: str,
    known_topology: Collection[str],
    scope_id: str | None = None,
    protocol_domains: Collection[str] = (),
) -> InvestigationScope:
    """Bind task seeds to inventory and intersect them with current read permissions."""
    topology = frozenset(
        normalize_device_name(device) for device in known_topology if device.strip()
    )
    domains = infer_protocol_domains(goal=task.goal, reported_context=task.reported_context)
    domains = domains | {
        domain.strip().casefold() for domain in protocol_domains if domain.strip()
    }

    # 种子由任务解释阶段一次性写入契约；只有手工构造的契约才需要现算。
    seeds = task.scope_seeds or extract_seeds(
        goal=task.goal, reported_context=task.reported_context
    )

    seed_devices: list[str] = []
    for seed in seeds:
        device = normalize_device_name(seed)
        if device in topology and device not in seed_devices:
            seed_devices.append(device)

    readable = {device for device in task.readable_devices if task.can_read(device)}
    if not readable:
        raise ContractViolation("no readable device is available to initialize a scope")

    observation = {device for device in seed_devices if device in readable}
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
    return InvestigationScope(
        scope_id=scope_id or f"scope:{case_id}:0",
        case_id=case_id,
        revision=0,
        targets=(),
        observation_targets=frozenset(observation),
        fault_search_targets=fault_targets,
        protocol_domains=frozenset(domains),
        frontier_targets=frozenset(
            device for device in seed_devices if device not in observation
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
    """Extend the current footprint using a request bound to its exact revision."""
    if request.case_id != current_scope.case_id:
        raise PermissionDenied("SCOPE_CASE_MISMATCH")
    if request.current_scope_ref != current_scope.scope_id:
        raise ContractViolation("SCOPE_REFERENCE_MISMATCH")
    if request.base_revision != current_scope.revision:
        raise ContractViolation(
            f"SCOPE_REVISION_MISMATCH: request is based on revision "
            f"{request.base_revision}, current scope is revision {current_scope.revision}"
        )
    if not request.rationale.strip():
        raise ContractViolation("UNJUSTIFIED_SCOPE_EXPANSION")

    proposed = {target.device for target in request.proposed_targets}
    unauthorized = sorted(device for device in proposed if not task.can_read(device))
    if unauthorized:
        raise PermissionDenied(
            "OUTSIDE_AUTHORIZED_SCOPE: " + ", ".join(unauthorized)
        )

    observation = current_scope.observation_targets | proposed
    if observation == current_scope.observation_targets:
        return current_scope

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
        readiness=ScopeReadiness.READY,
        task_contract_revision=current_scope.task_contract_revision,
    )


def initial_footprint(
    rows: Collection[ObservationRecord], *, scope: InvestigationScope, epochs: ContextEpochs,
    permits: Callable[[ObservationRecord], bool],
) -> InvestigationScope:
    """Extend the initial footprint only with complete, current and authorized reads."""
    devices = {
        row.device for row in rows
        if permits(row) and row.status is ObservationStatus.SUCCEEDED
        and not row.truncated and row.raw_archive_status != "FAILED"
        and row.normalization_status != "FAILED"
        and row.payload.get("config_epoch") == epochs.config_epoch
        and row.payload.get("state_epoch") == epochs.state_epoch
        and (row.operation != READ_CLI or complete_stdout_digest(row) is not None)
    } - scope.observation_targets
    if not devices:
        return scope
    return InvestigationScope.model_validate(scope.model_dump() | {
        "revision": scope.revision + 1,
        "observation_targets": scope.observation_targets | devices,
        "frontier_targets": scope.frontier_targets - devices,
        "readiness": ScopeReadiness.READY,
        "readiness_detail": "",
    })
