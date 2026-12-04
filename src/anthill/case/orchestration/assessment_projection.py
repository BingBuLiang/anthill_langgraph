"""Project the latest admitted judgments against current material and assignment scope."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime

from anthill.contracts.claims import AtomicClaim
from anthill.contracts.findings import VerificationFinding
from anthill.contracts.goals import (
    AssessmentPremise,
    AssessmentRecord,
    GoalAnalysis,
    GoalAssessment,
    VerificationAssignment,
    VerificationCognitionRecord,
    VerificationGoal,
)


@dataclass(frozen=True, slots=True)
class AssessmentContext:
    """Snapshot of the assignment and cited material available to the Host."""

    scope_revision: int
    assignment_applicable: bool
    # Material ID -> original observation IDs. Empty closure is never field grounding.
    spans: Mapping[str, str] = field(default_factory=dict)
    evidence: Mapping[str, str] = field(default_factory=dict)
    interpretations: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    interpretation_basis_digests: Mapping[str, str] = field(default_factory=dict)
    findings: tuple[tuple[AtomicClaim, VerificationFinding], ...] = ()
    absence_domains: Mapping[str, str] = field(default_factory=dict)
    observation_times: Mapping[str, datetime] = field(default_factory=dict)
    observation_epochs: Mapping[str, tuple[str | None, str | None]] = field(default_factory=dict)
    # Only references with an authoritative exclusion cause need an entry here.
    material_issues: Mapping[str, str] = field(default_factory=dict)
    assessment_issues: Mapping[str, tuple[str, ...]] = field(default_factory=dict)


def premise_addresses_scope(goal: VerificationGoal, premise: AssessmentPremise) -> bool:
    """Treat free-text narrowing as an Agent assertion bound to a known obligation."""
    return (
        goal.assessment_scope is None or premise.conclusion_scope == goal.assessment_scope
        or bool(premise.addresses_refs)
        and set(premise.addresses_refs) <= goal.plan_addressable_refs
    )


def compatible_premise_dependency(
    goal: VerificationGoal, premise: AssessmentPremise, dependency: AssessmentPremise,
) -> bool:
    return (
        premise.conclusion_scope == dependency.conclusion_scope
        or dependency.conclusion_scope == goal.assessment_scope
        or bool(set(premise.addresses_refs) & set(dependency.addresses_refs))
    )


def _material_issues(
    row: AssessmentRecord, context: AssessmentContext,
    findings: Mapping[str, AtomicClaim],
) -> tuple[str, ...]:
    item = row.proposal
    issues = set(context.assessment_issues.get(row.assessment_id, ()))
    span_refs = set(item.span_refs)
    for ref in item.interpretation_refs:
        if not (closure := context.interpretations.get(ref)):
            issues.add(f"INTERPRETATION_NOT_CURRENT:{ref}")
        else:
            span_refs.update(closure)
            digest = context.interpretation_basis_digests.get(ref)
            if digest is None or row.interpretation_basis_digests.get(ref) != digest:
                issues.add(f"INTERPRETATION_BASIS_CHANGED:{ref}")
    if span_refs != set(row.grounding_span_refs):
        issues.add("GROUNDING_CLOSURE_CHANGED")
    for code, refs, material in (
        ("SPAN_NOT_CURRENT", span_refs, context.spans),
        ("EVIDENCE_NOT_CURRENT", item.evidence_refs, context.evidence),
        ("FINDING_NOT_CURRENT", item.finding_refs, findings),
    ):
        for ref in refs:
            if ref not in material:
                issues.add(f"{context.material_issues.get(ref, code)}:{ref}")
    if item.absence_domain is not None and not any(
        context.absence_domains.get(ref) == item.absence_domain for ref in item.evidence_refs
    ):
        issues.add("ABSENCE_COVERAGE_REQUIRED")
    if item.finding_claim is not None:
        for ref in item.finding_refs:
            if ref in findings and findings[ref] != item.finding_claim:
                issues.add(f"FINDING_PREMISE_MISMATCH:{ref}")
    return tuple(sorted(issues))


def project_assessment(
    assignment: VerificationAssignment,
    records: tuple[AssessmentRecord, ...],
    context: AssessmentContext,
    goal_analysis: GoalAnalysis | None = None,
    cognition: tuple[VerificationCognitionRecord, ...] = (),
) -> GoalAssessment:
    goal = assignment.goal
    if goal_analysis is not None:
        goal = goal.model_copy(update=goal_analysis.model_dump(exclude={"rationale"}))
    excluded: dict[str, tuple[str, ...]] = {}
    plan: dict[str, AssessmentRecord] = {}
    seen: set[str] = set()
    reasons: set[str] = set()
    applicable_assignment = (
        context.assignment_applicable and context.scope_revision == assignment.granted_scope.revision
    )
    if not applicable_assignment:
        reasons.add("ASSESSMENT_CONTEXT_CHANGED")

    for row in sorted(records, key=lambda row: (row.plan_revision, row.assessment_id)):
        if not (
            row.premise_id and row.plan_revision > 0
            and (row.case_id, row.goal_id, row.assignment_ref, row.producer_ref, row.case_revision)
            == (goal.case_id, goal.goal_id, assignment.assignment_ref,
                assignment.assignment_ref, goal.diagnosis_revision)
            and row.scope_revision == assignment.granted_scope.revision
        ):
            excluded[row.assessment_id] = ("ASSESSMENT_IDENTITY_MISMATCH",)
            continue
        prior = plan.get(row.premise_id)
        if row.assessment_id in seen or (
            row.previous_assessment_ref != (prior.assessment_id if prior else None)
        ) or (prior and row.plan_revision <= prior.plan_revision):
            excluded[row.assessment_id] = ("ASSESSMENT_REVISION_MISMATCH",)
            continue
        seen.add(row.assessment_id)
        plan[row.premise_id] = row

    findings = {finding.finding_id: claim for claim, finding in context.findings}
    current: dict[str, AssessmentRecord] = {}
    for ref, row in plan.items():
        item = row.proposal
        issues = set(_material_issues(row, context, findings))
        if row.withdrawn:
            issues.add("ASSESSMENT_WITHDRAWN")
        if not applicable_assignment:
            issues.add("ASSESSMENT_CONTEXT_CHANGED")
        if row.direct_goal_answer:
            if item.statement != goal.proposition:
                issues.add("ASSESSMENT_PROPOSITION_MISMATCH")
            if (item.conclusion_scope, item.causal_scope) != (
                goal.assessment_scope, goal.causal_scope
            ):
                issues.add("ASSESSMENT_SCOPE_CHANGED")
        elif not premise_addresses_scope(goal, item):
            issues.add("PREMISE_SCOPE_MISMATCH")
        if issues:
            excluded[row.assessment_id] = tuple(sorted(issues))
            continue
        current[ref] = row

    cognition_by_ref = {row.ref: row for row in cognition}
    inactive = {row.supersedes for row in cognition if row.supersedes}
    inactive.update(row.ref for row in cognition if row.withdrawn)
    assessment_ids = {row.assessment_id for row in records}
    while True:
        live = {row.assessment_id for row in current.values()}
        unavailable = inactive | (assessment_ids - live)
        new_inactive = {
            row.ref for row in cognition_by_ref.values()
            if unavailable.intersection(row.basis_refs)
        }
        invalid = {
            ref for ref, row in current.items() if row.argument and (
                row.argument.subject_ref in unavailable
                or unavailable.intersection(row.argument.basis_refs)
            )
        }
        if not invalid and new_inactive <= inactive:
            break
        inactive.update(new_inactive)
        for ref in invalid:
            row = current.pop(ref)
            excluded[row.assessment_id] = ("VERIFICATION_DEPENDENCY_NOT_CURRENT",)

    # A new, inapplicable revision leaves the proposition without a current judgment.
    # Its predecessor remains available in history and cannot silently become current.
    direct = max(
        (row for row in plan.values() if row.direct_goal_answer),
        key=lambda row: row.plan_revision,
        default=None,
    )
    if direct is not None and direct.premise_id not in current:
        reasons.add("GOAL_ASSESSMENT_NOT_CURRENT")
        direct = None
    if direct is None:
        reasons.add("NO_CURRENT_GOAL_ASSESSMENT")
    return GoalAssessment(
        case_id=goal.case_id, goal_id=goal.goal_id, assignment_ref=assignment.assignment_ref,
        parent_goal_ref=goal.parent_goal_ref,
        diagnosis_revision=goal.diagnosis_revision, scope_revision=context.scope_revision,
        statement=goal.proposition, scope=goal.assessment_scope,
        causal_scope=goal.causal_scope, status=direct.proposal.assessment if direct else None,
        plan_revision=max((row.plan_revision for row in records), default=0),
        plan_assessment_refs=tuple(sorted(row.assessment_id for row in plan.values())),
        applicable_assessment_refs=tuple(sorted(row.assessment_id for row in current.values())),
        basis_assessment_refs=(direct.assessment_id,) if direct else (),
        observation_times=dict(sorted(context.observation_times.items())),
        observation_epochs=dict(sorted(context.observation_epochs.items())),
        material_observation_refs=dict(sorted({**context.spans, **context.evidence}.items())),
        excluded_assessments=dict(sorted(excluded.items())),
        reason_codes=tuple(sorted(reasons)),
        limitations=direct.proposal.limitations if direct else (),
        explanation=direct.proposal.explanation if direct else None,
    )
