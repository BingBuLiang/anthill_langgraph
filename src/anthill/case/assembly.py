"""Shared types for assembling a verification delegation."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from anthill.host.budget import BudgetLedger
from anthill.contracts.goals import VerificationAssignment, VerificationRequestPayload
from anthill.contracts.scopes import InvestigationScope, InvestigationTarget


@dataclass(frozen=True, slots=True)
class Assembly[HostT]:
    """一次委派所需的已装配依赖。"""

    assignment: VerificationAssignment
    host: HostT


type AssembleDelegation[HostT] = Callable[
    [
        InvestigationScope,
        VerificationRequestPayload,
        Sequence[InvestigationTarget],
        BudgetLedger,
    ],
    Assembly[HostT],
]
