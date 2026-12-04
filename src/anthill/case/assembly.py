"""Shared types for assembling a verification delegation."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from anthill.case.budget import BudgetLedger
from anthill.contracts.goals import CliCaptureAccess, VerificationAssignment, VerificationGoal
from anthill.contracts.scopes import InvestigationScope, InvestigationTarget
from anthill.evidence.observations import InMemoryObservationStore
from anthill.network.capabilities import CapabilityRegistry
from anthill.network.gateway import GatekeepingReadGateway
from anthill.verification.checkers.runtime import MemoryFindingStore


@dataclass(frozen=True, slots=True)
class Assembly[HostT]:
    """一次委派所需的已装配依赖。"""

    goal: VerificationGoal
    assignment: VerificationAssignment
    host: HostT
    gateway: GatekeepingReadGateway
    capabilities: CapabilityRegistry
    findings: MemoryFindingStore
    observations: InMemoryObservationStore


type AssembleDelegation[HostT] = Callable[
    [
        InvestigationScope,
        VerificationGoal,
        Sequence[InvestigationTarget],
        BudgetLedger,
        str | None,
        dict[str, dict[str, CliCaptureAccess]],
    ],
    Assembly[HostT],
]
