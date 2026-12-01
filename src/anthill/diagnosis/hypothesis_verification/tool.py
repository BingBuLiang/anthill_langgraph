"""The supervisor's typed tool for invoking the verification worker."""

from collections.abc import Callable
from dataclasses import dataclass

from pydantic import Field

from anthill.contracts.base import StrictModel
from anthill.contracts.goals import (
    VerificationAssignment,
    VerificationGoalProposal,
    VerificationReport,
)
from anthill.contracts.scopes import InvestigationTarget
from anthill.diagnosis.hypothesis_verification.agent import HypothesisVerificationAgent


class VerificationCall(StrictModel):
    goal: VerificationGoalProposal
    requested_operation: str | None = Field(default=None, min_length=1, max_length=80)
    targets: tuple[InvestigationTarget, ...] = Field(min_length=1, max_length=4)


@dataclass(frozen=True, slots=True)
class VerificationWork:
    assignment: VerificationAssignment
    worker: HypothesisVerificationAgent
    commit: Callable[[VerificationReport | None, str | None], None]
    started: Callable[[], None] = lambda: None


class VerifyHypothesisTool:
    def __init__(
        self, authorize: Callable[[VerificationCall], VerificationWork | VerificationReport]
    ) -> None:
        self._authorize = authorize

    async def __call__(self, call: VerificationCall) -> VerificationReport:
        work = self._authorize(call)
        if isinstance(work, VerificationReport):
            return work
        work.started()
        try:
            report = await work.worker.run(work.assignment)
        except BaseException as error:
            try:
                work.commit(None, type(error).__name__)
            except BaseException as commit_error:
                commit_error.add_note(
                    "Failed to persist verification interruption; "
                    f"the original {type(error).__name__} is chained as the cause."
                )
                raise commit_error from error
            raise
        work.commit(report, None)
        return report
