"""Verification planning interface and deterministic fake."""

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Protocol

from anthill.contracts.evidence import EvidenceRecord
from anthill.contracts.findings import VerificationFinding
from anthill.contracts.goals import VerificationGoal, VerificationPlanProposal


@dataclass(frozen=True, slots=True)
class VerificationProgress:
    rounds: int
    findings: tuple[VerificationFinding, ...]
    gaps: tuple[str, ...]
    observed_evidence: tuple[EvidenceRecord, ...] = ()
    read_statuses: tuple[str, ...] = ()


class PlannerExhausted(Exception):
    """The planner has no additional proposals."""


class VerificationPlanner(Protocol):
    async def propose_next(
        self, goal: VerificationGoal, progress: VerificationProgress
    ) -> VerificationPlanProposal: ...


class FakeVerificationPlanner:
    def __init__(self, plans: Iterable[VerificationPlanProposal]) -> None:
        self._plans = iter(plan.model_copy(deep=True) for plan in plans)

    async def propose_next(
        self, goal: VerificationGoal, progress: VerificationProgress
    ) -> VerificationPlanProposal:
        plan = next(self._plans, None)
        if plan is None:
            raise PlannerExhausted
        if plan.goal_id != goal.goal_id:
            raise ValueError("Goal mismatch")
        return plan
