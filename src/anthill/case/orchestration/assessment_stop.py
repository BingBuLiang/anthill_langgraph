"""Record investigation boundaries independently of the evidential judgment."""

from anthill.contracts.goals import AssessmentStop, GoalAssessment


def finish_assessment(
    assessment: GoalAssessment | None, stop: AssessmentStop | None, assignment_reason: str,
) -> AssessmentStop | None:
    if assessment is None:
        return None
    if assignment_reason in {
        "ROUND_LIMIT", "BUDGET_EXCEEDED", "DEADLINE_REACHED", "ASSIGNMENT_INACTIVE",
        "ASSIGNMENT_LEASE_UNAVAILABLE", "ASSIGNMENT_REVOKED", "STALE_ASSIGNMENT_SCOPE",
    }:
        return AssessmentStop(kind="RESOURCE", reason_code=assignment_reason)
    if stop is not None:
        return stop
    return AssessmentStop(kind="EPISTEMIC", reason_code=assignment_reason)
