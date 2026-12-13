"""Current executable operations and budget facts, never a decision about the next action."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from pydantic import JsonValue

from anthill.contracts.context_pack import ContextPack
from anthill.contracts.enums import BudgetResource
from anthill.contracts.network import READ_CLI, ReadRequest
from anthill.host.budget import BudgetLedger, protected_resources
from anthill.network.gateway import GatekeepingReadGateway

if TYPE_CHECKING:
    from anthill.host.diagnosis_session import DiagnosisSession


def exact_replay_commands(
    session: DiagnosisSession, gateway: GatekeepingReadGateway, device: str,
    permits: Callable[[ReadRequest], bool] | None = None,
) -> tuple[str, ...] | None:
    task = session.case.task
    return gateway.replay_commands(
        device, case_id=session.case.case_id,
        authorized=device in session.readable_devices() and READ_CLI in (
            task.allowed_operations - task.denied_operations
        ),
        permits=permits,
    )


def action_availability(
    session: DiagnosisSession, gateway: GatekeepingReadGateway, context: ContextPack,
) -> dict[str, JsonValue]:
    state = context.epistemic_state
    allowed_reads = (
        session.case.task.allowed_operations
        & (session.capabilities.operations | {READ_CLI}) - session.case.task.denied_operations
    )
    if (supported := gateway.supported_operations) is not None:
        allowed_reads &= supported
    verification_devices = sorted(
        session.delegation_authority().observation_targets & session.readable_devices()
    )
    read_unavailable = (
        "RAW_OUTPUT_ARCHIVE_FAILED"
        if session.archive_failed
        else "NETWORK_READ_BUDGET_EXHAUSTED"
        if session.budget.remaining(BudgetResource.NETWORK_READ) == 0
        else "NO_AUTHORIZED_READ_OPERATION"
        if not allowed_reads or not verification_devices
        else None
    )
    availability: dict[str, JsonValue] = {
        "verify": {
            "available": bool(
                verification_devices
                and not session.archive_failed
                and verification_calls(session.budget) > 2
                and bool(state.hypotheses)
            ),
            "authorized_focus_devices": list[JsonValue](verification_devices),
            "potential_observation_operations": list[JsonValue](sorted(allowed_reads))
            if read_unavailable is None else [],
        },
        "authorized_network_operations": list[JsonValue](sorted(allowed_reads))
        if read_unavailable is None else [],
        "network_read_unavailable_reason": read_unavailable,
    }
    return availability


def verification_calls(budget: BudgetLedger) -> int:
    return budget.available(BudgetResource.LLM_CALL) + sum(
        protected_resources(budget, purpose).get(BudgetResource.LLM_CALL, 0)
        for purpose in ("verification", "settlement")
    )
