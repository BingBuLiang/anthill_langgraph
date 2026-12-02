"""Execute and settle one authorized verification assignment."""

from collections.abc import Callable
from dataclasses import dataclass

from anthill.contracts.goals import VerificationAssignment, VerificationReport
from anthill.diagnosis.hypothesis_verification.agent import HypothesisVerificationAgent


@dataclass(frozen=True, slots=True)
class VerificationWork:
    assignment: VerificationAssignment
    worker: HypothesisVerificationAgent
    commit: Callable[[VerificationReport | None, str | None], None]
    started: Callable[[], None] = lambda: None


    async def run(self) -> VerificationReport:
        self.started()
        try:
            report = await self.worker.run(self.assignment)
        except BaseException as error:
            try:
                self.commit(None, type(error).__name__)
            except BaseException as commit_error:
                commit_error.add_note(
                    "Failed to persist verification interruption; "
                    f"the original {type(error).__name__} is chained as the cause."
                )
                raise commit_error from error
            raise
        self.commit(report, None)
        return report
