"""Initial task hints for display. They neither grant nor restrict access."""

from __future__ import annotations

from collections.abc import Collection

from anthill.entrypoints.interpretation import (
    extract_seeds,
    infer_protocol_domains,
    normalize_device_name,
)
from anthill.reasoning.fault_targets import fault_search_targets
from anthill.case.records import TaskContract
from anthill.contracts.errors import ContractViolation
from anthill.host.scopes import InvestigationScope, ScopeReadiness


def task_protocol_domains(task: TaskContract) -> frozenset[str]:
    """Keep explicit and inferred task hints available on recovery, without a Grant."""
    inferred = infer_protocol_domains(goal=task.goal, reported_context=task.reported_context)
    return frozenset(inferred) | {
        item.strip().casefold() for item in task.protocol_domains if item.strip()
    }


def initialize_scope(
    *,
    task: TaskContract,
    case_id: str,
    known_topology: Collection[str],
    scope_id: str | None = None,
) -> InvestigationScope:
    """Project task hints without assigning investigation targets."""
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

    readable = {device for device in task.readable_devices if task.can_read(device)}
    if not readable:
        raise ContractViolation("no readable device in task")

    observation = {device for device in seed_devices if device in readable}
    rationale = "initial symptom-driven scope"
    readiness = ScopeReadiness.READY
    readiness_detail = ""
    if not observation:
        # 绑定不上任何可读设备：保持空足迹，而不是放宽成“全部可读设备”。
        readiness = ScopeReadiness.DISCOVERY_REQUIRED
        readiness_detail = "No readable device matched the task hints; discovery can identify related devices."
        rationale = "The initial set stays empty rather than implying every readable device is relevant."

    fault_targets = fault_search_targets(task, observation)
    return InvestigationScope(
        scope_id=scope_id or f"scope:{case_id}:0",
        case_id=case_id,
        revision=0,
        targets=(),
        observation_targets=frozenset(observation),
        fault_search_targets=fault_targets,
        protocol_domains=task_protocol_domains(task),
        frontier_targets=frozenset(
            device for device in seed_devices if device not in observation
        ),
        rationale=rationale,
        readiness=readiness,
        readiness_detail=readiness_detail,
        task_contract_revision=task.revision,
    )
