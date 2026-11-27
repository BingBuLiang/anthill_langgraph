"""Current open-assessment stop policy. Formal discharge is independent."""

from anthill.contracts.goals import AssessmentStop, GoalAssessment

_POLICY_LIMITS = frozenset({
    "EXCLUSIVITY_NOT_ESTABLISHED", "INDEPENDENT_REPAIR_VERIFICATION_REQUIRED",
})


def assessment_stop(assessment: GoalAssessment | None) -> AssessmentStop | None:
    if assessment is None or "ASSESSMENT_CONTEXT_CHANGED" in assessment.reason_codes:
        return None
    if assessment.blocking_conflict_refs:
        return None
    if assessment.status == "SUPPORTED":
        return AssessmentStop(kind="SUFFICIENT", reason_code="CURRENT_ASSESSMENT_SUPPORTED")
    if assessment.status == "REFUTED":
        return AssessmentStop(kind="REFUTATION", reason_code="CURRENT_ASSESSMENT_REFUTED")
    limits = _POLICY_LIMITS.intersection(assessment.reason_codes)
    if limits and assessment.plan_revision and (
        assessment.witness_refs or not assessment.investigation_premise_refs
    ):
        return AssessmentStop(kind="EPISTEMIC", reason_code=min(limits))
    return None


def finish_assessment(
    assessment: GoalAssessment | None, stop: AssessmentStop | None, assignment_reason: str,
) -> AssessmentStop | None:
    if assessment is None:
        return None
    if current := assessment_stop(assessment):
        return current
    if assignment_reason in {
        "ROUND_LIMIT", "BUDGET_EXCEEDED", "DEADLINE_REACHED", "ASSIGNMENT_INACTIVE",
        "ASSIGNMENT_LEASE_UNAVAILABLE", "ASSIGNMENT_REVOKED", "STALE_ASSIGNMENT_SCOPE",
    }:
        return AssessmentStop(kind="RESOURCE", reason_code=assignment_reason)
    limits = _POLICY_LIMITS.intersection(assessment.reason_codes)
    if limits and not assessment.blocking_conflict_refs:
        return AssessmentStop(kind="EPISTEMIC", reason_code=min(limits))
    if stop is not None and stop.kind in {"EPISTEMIC", "RESOURCE"}:
        return stop
    reason = (
        "ASSESSMENT_APPLICABILITY_CHANGED"
        if assignment_reason in {"CURRENT_ASSESSMENT_SUPPORTED", "CURRENT_ASSESSMENT_REFUTED"}
        else assignment_reason
    )
    return AssessmentStop(kind="EPISTEMIC", reason_code=reason)
