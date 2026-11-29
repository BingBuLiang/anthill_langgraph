"""Pure, assignment-local aggregation of Host-admitted Agent judgments."""

import re
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime

from anthill.contracts.claims import AtomicClaim
from anthill.contracts.enums import TargetTimeSemantics, TruthValue
from anthill.contracts.findings import VerificationFinding
from anthill.contracts.goals import (
    AssessmentPremise,
    AssessmentRecord,
    GoalAnalysis,
    GoalAssessment,
    LocalAssessmentJudgment,
    VerificationAssignment,
    VerificationGoal,
    VerificationGoalProposal,
    VerificationPurpose,
)

ASSESSMENT_RULE_VERSION = "SEA-A3.3"

_CAUSAL = re.compile(
    r"\b(?:root cause|cause[ds]?|causal|contribut\w*|due to|resulted in|responsible for)\b"
    r"|\bconfirm(?:s|ing)?\b[^?;]{0,160}\b(?:drop(?:ped|s)?|den(?:y|ied|ies)|reject(?:ed|s)?|block(?:ed|s)?) by\b"
    r"|\bwhy\b|\bexplain\b.{0,40}\b(?:issue|fault|failure|outage)\b"
    r"|根因|导致|因果|归因|故障贡献|引发|为什么", re.I,
)
_SCOPE_MARKERS = (
    ("REPAIR_SUFFICIENCY", re.compile(
        r"\b(?:will|guarantee[ds]?)\b.{0,60}\b(?:restore|fix|recover)\b|一定恢复|修复充分", re.I,
    )),
    ("SOLE_CAUSE", re.compile(
        r"\b(?:sole|only|unique|exclusive)\s+(?:root )?cause\b|唯一根因|唯一原因", re.I,
    )),
    ("PRIMARY_CAUSE", re.compile(
        r"\b(?:primary|main|dominant)\s+(?:root )?cause\b|主要原因|主因", re.I,
    )),
)
_ABSENCE = re.compile(
    r"\b(?:absent|does not exist|no (?:route|record|log|configuration|entry))\b|不存在|未发现",
    re.I,
)
_ACTUAL = re.compile(
    r"\b(?:actually|contributed to|did .{0,50} contribute)\b|实际贡献|实际导致", re.I,
)
_TENTATIVE = re.compile(r"\b(?:possible|plausible|may|might|could)\b|可能|或许", re.I)
_CONTINUOUS = re.compile(
    r"\b(?:continuously|throughout|persistent|persisted|uninterrupted)\b|持续|始终|全程", re.I,
)


@dataclass(frozen=True, slots=True)
class AssessmentContext:
    """Values captured by the Host before evaluating the plan."""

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
    observation_devices: Mapping[str, str] = field(default_factory=dict)
    observation_epochs: Mapping[str, tuple[str | None, str | None]] = field(default_factory=dict)
    # Only references with an authoritative exclusion cause need an entry here.
    material_issues: Mapping[str, str] = field(default_factory=dict)
    assessment_issues: Mapping[str, tuple[str, ...]] = field(default_factory=dict)


def goal_classification_issue(goal: VerificationGoal | VerificationGoalProposal) -> str | None:
    tier = goal.assessment_tier
    if tier is None:
        return "TARGET_CLASSIFICATION_REQUIRED"
    if tier < 3 and (
        goal.purpose in {
            VerificationPurpose.RESOLVE_CAUSAL_LINK, VerificationPurpose.FALSIFY_MECHANISM,
        }
        or _CAUSAL.search(goal.question)
        or any(pattern.search(goal.question) for _, pattern in _SCOPE_MARKERS)
    ):
        return "TARGET_TIER_MISMATCH"
    for scope, pattern in _SCOPE_MARKERS:
        if pattern.search(goal.question) and scope != goal.causal_scope:
            return "TARGET_CAUSAL_SCOPE_MISMATCH"
    if (
        goal.causal_scope == "POSSIBLE_CAUSE"
        and _ACTUAL.search(goal.question)
        and not _TENTATIVE.search(goal.question)
    ):
        return "TARGET_CAUSAL_SCOPE_MISMATCH"
    if goal.assessment_conjuncts and goal.question != " AND ".join(goal.assessment_conjuncts):
        return "TARGET_CONJUNCTION_MISMATCH"
    return None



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
        dependency.alternative_group in {None, premise.alternative_group}
        and (
            premise.conclusion_scope == dependency.conclusion_scope
            or dependency.conclusion_scope == goal.assessment_scope
            or bool(set(premise.addresses_refs) & set(dependency.addresses_refs))
        )
    )


def direct_assessment_scope(goal: VerificationGoal) -> str | None:
    """Return the bound scope only for a simple factual or relational goal."""
    if goal.assessment_tier != 1 or goal.assessment_conjuncts:
        return None
    if goal_classification_issue(goal):
        return None
    if re.search(
        r"\b(?:actual(?:ly)?|prevent(?:ed|s)?|trigger(?:ed|s)?|led to|because of)\b"
        r"|\b(?:given|under)\b.{0,30}\b(?:input|condition|assumption)s?\b"
        r"|实际发生|阻止|触发", goal.question, re.I,
    ):
        return None
    return goal.assessment_scope



def depends_on_hypothesis_revision(records: tuple[AssessmentRecord, ...]) -> bool:
    """A direct answer tracks its bound proposition; plans track hypothesis revisions."""
    return not records or any(not row.direct_goal_answer for row in records)


def _and(states: tuple[LocalAssessmentJudgment, ...]) -> LocalAssessmentJudgment:
    if "REFUTED" in states:
        return "REFUTED"
    if states and all(state == "SUPPORTED" for state in states):
        return "SUPPORTED"
    return "UNRESOLVED"


def _compatible_epochs(observations: set[str], context: AssessmentContext) -> bool:
    by_device: dict[tuple[str, int], set[str]] = defaultdict(set)
    for ref in observations:
        device = context.observation_devices.get(ref)
        if device is not None:
            for index, epoch in enumerate(context.observation_epochs.get(ref, ())):
                if epoch is not None:
                    by_device[device, index].add(epoch)
    return all(len(values) == 1 for values in by_device.values())



def assessment_requires_absence(item: AssessmentPremise) -> bool:
    return item.absence_domain is not None or (
        item.assessment == "SUPPORTED" and bool(_ABSENCE.search(item.statement))
    )


def _material(
    row: AssessmentRecord, context: AssessmentContext,
    findings: Mapping[str, tuple[AtomicClaim, VerificationFinding]],
) -> tuple[set[str], tuple[str, ...]]:
    item = row.proposal
    issues = set()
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
    observations = set()
    for key, refs, materials in (
        ("SPAN_NOT_CURRENT", span_refs, context.spans),
        ("EVIDENCE_NOT_CURRENT", set(item.evidence_refs), context.evidence),
    ):
        for ref in refs:
            if origin := materials.get(ref):
                observations.add(origin)
            else:
                issues.add(f"{context.material_issues.get(ref, key)}:{ref}")

    expected = {"SUPPORTED": TruthValue.TRUE, "REFUTED": TruthValue.FALSE}.get(item.assessment)
    exact_proof = False
    continuous_proof = False
    for ref in item.finding_refs:
        pair = findings.get(ref)
        if pair is None:
            issues.add(f"FINDING_NOT_CURRENT:{ref}")
        elif item.finding_claim is None or item.finding_claim != pair[0]:
            issues.add(f"FINDING_PREMISE_MISMATCH:{ref}")
        elif pair[1].assertion_truth is expected:
            exact_proof = True
            evaluation = pair[1].evaluation
            continuous_proof |= (
                evaluation.target_time_end is not None
                and evaluation.target_time_semantics == TargetTimeSemantics.HOLDS_THROUGHOUT
            )
            observations.update(
                context.evidence[ev] for ev in pair[1].evidence_refs if ev in context.evidence
            )
        elif expected is not None:
            issues.add(f"FINDING_JUDGMENT_MISMATCH:{ref}")

    if expected is not None or item.rival_disposition in {"WEAKENED", "MAY_COEXIST"}:
        if not observations and not exact_proof:
            issues.add("FIELD_BASIS_REQUIRED")
        if assessment_requires_absence(item) and not exact_proof:
            domains = {
                context.absence_domains[ref] for ref in item.evidence_refs
                if ref in context.evidence and ref in context.absence_domains
            }
            if item.absence_domain not in domains and (
                item.absence_domain is not None or len(domains) != 1
            ):
                issues.add("ABSENCE_COVERAGE_REQUIRED")
        if item.assessment == "REFUTED" and not (item.coverage_explanation or exact_proof):
            issues.add("REFUTATION_COVERAGE_REQUIRED")
        if item.assessment == "SUPPORTED" and _CONTINUOUS.search(item.statement) and not (
            continuous_proof
        ):
            issues.add("CONTINUOUS_TARGET_COVERAGE_REQUIRED")
    if not _compatible_epochs(observations, context):
        issues.add("JOINT_OBSERVATION_EPOCH_CONFLICT")
    return observations, tuple(sorted(issues))


def aggregate_assessment(
    assignment: VerificationAssignment,
    records: tuple[AssessmentRecord, ...],
    context: AssessmentContext,
    goal_analysis: GoalAnalysis | None = None,
) -> GoalAssessment:
    goal = assignment.goal
    if goal_analysis is not None:
        goal = goal.model_copy(update=goal_analysis.model_dump(exclude={"rationale"}))
    reasons = set()
    excluded: dict[str, tuple[str, ...]] = {}
    history: dict[str, list[AssessmentRecord]] = defaultdict(list)
    seen: dict[str, AssessmentRecord] = {}
    for row in sorted(records, key=lambda row: (row.plan_revision, row.assessment_id)):
        if not (
            row.premise_id and row.plan_revision > 0
            and (row.case_id, row.goal_id, row.assignment_ref, row.producer_ref, row.case_revision)
            == (goal.case_id, goal.goal_id, assignment.assignment_ref,
                assignment.assignment_ref, goal.diagnosis_revision)
            and row.scope_revision == assignment.granted_scope.revision
            and row.proposal.goal_id in {None, goal.goal_id}
        ):
            excluded[row.assessment_id] = ("ASSESSMENT_IDENTITY_MISMATCH",)
            reasons.add("INVALID_PLAN_HISTORY")
            continue
        prior = history[row.premise_id]
        if row.assessment_id in seen or (
            row.previous_assessment_ref != (prior[-1].assessment_id if prior else None)
        ) or (prior and row.plan_revision <= prior[-1].plan_revision):
            excluded[row.assessment_id] = ("ASSESSMENT_REVISION_MISMATCH",)
            reasons.add("INVALID_PLAN_HISTORY")
            continue
        seen[row.assessment_id] = row
        prior.append(row)

    plan = {ref: rows[-1] for ref, rows in history.items()}
    if not plan:
        reasons.add("EMPTY_ASSESSMENT_PLAN")
    if not context.assignment_applicable:
        reasons.add("ASSESSMENT_CONTEXT_CHANGED")
    classification = goal_classification_issue(goal)
    if classification:
        reasons.add(classification)
    tier = goal.assessment_tier
    causal_scope = goal.causal_scope
    scope = goal.assessment_scope
    scoped = {
        ref for ref, row in plan.items() if premise_addresses_scope(goal, row.proposal)
    }
    if scoped != plan.keys():
        reasons.add("PREMISE_SCOPE_MISMATCH")
    findings = {finding.finding_id: (claim, finding) for claim, finding in context.findings}
    formal_basis = {}
    states: dict[str, LocalAssessmentJudgment] = {}
    conflicts = set()
    conflict_reasons: dict[str, set[str]] = defaultdict(set)
    applicable: dict[str, list[AssessmentRecord]] = defaultdict(list)
    origins: dict[str, set[str]] = {}
    grounded = set()
    dependencies: dict[str, tuple[str, ...]] = {}
    # Evaluate dependencies before their dependents, including dependencies added later.
    ordered: list[str] = []
    visiting: set[str] = set()
    visited: set[str] = set()
    def visit(ref: str) -> None:
        if ref in visited or ref in visiting:
            return
        visiting.add(ref)
        for dep in plan[ref].proposal.requires_premise_refs:
            if dep in plan:
                visit(dep)
        visiting.remove(ref)
        visited.add(ref)
        ordered.append(ref)
    for ref in plan:
        visit(ref)
    for ref in ordered:
        row = plan[ref]
        item = row.proposal
        deps = item.requires_premise_refs
        dependencies[ref] = deps
        invalid_dependencies = any(
            dep not in states or dep not in scoped
            or not compatible_premise_dependency(goal, item, plan[dep].proposal)
            for dep in deps
        )
        if invalid_dependencies:
            reasons.add("INVALID_PREMISE_DEPENDENCY")

        dependency_epoch = 0
        for before, after in zip(history[ref], history[ref][1:], strict=False):
            if set(before.proposal.requires_premise_refs) != set(
                after.proposal.requires_premise_refs
            ):
                dependency_epoch = after.plan_revision
        for candidate in history[ref]:
            source_ids, material_issues = _material(candidate, context, findings)
            issues = [*material_issues, *context.assessment_issues.get(candidate.assessment_id, ())]
            if candidate.plan_revision < dependency_epoch:
                issues.append("PREMISE_DEPENDENCIES_CHANGED")
            if not context.assignment_applicable:
                issues.append("ASSESSMENT_CONTEXT_CHANGED")
            if ref not in scoped:
                issues.append("PREMISE_SCOPE_MISMATCH")
            if invalid_dependencies or any(
                states[dep] != "SUPPORTED" or not any(
                    basis.plan_revision < candidate.plan_revision
                    and basis.proposal.assessment == "SUPPORTED" for basis in applicable[dep]
                )
                for dep in deps
            ):
                issues.append("PREMISE_DEPENDENCY_NOT_SUPPORTED")
            if issues:
                excluded[candidate.assessment_id] = tuple(sorted(set(issues)))
                continue
            applicable[ref].append(candidate)
            origins[candidate.assessment_id] = source_ids

        # An unresolved revision reopens the premise. Its prior observations still
        # participate in conflict detection while their material remains applicable.
        judgments: set[LocalAssessmentJudgment] = {
            basis.proposal.assessment for basis in applicable[ref]
            if basis.proposal.assessment != "UNRESOLVED"
        }
        if (
            item.finding_claim is not None and item.premise_role in {"FACTUAL", "STRUCTURAL"}
            and ref in scoped and context.assignment_applicable
        ):
            for claim, finding in findings.values():
                if claim != item.finding_claim:
                    continue
                formal_basis[finding.finding_id] = finding.assertion_truth.value
                if (
                    finding.assertion_truth == TruthValue.INCONSISTENT
                    or finding.assertion_truth == TruthValue.TRUE and "REFUTED" in judgments
                    or finding.assertion_truth == TruthValue.FALSE and "SUPPORTED" in judgments
                ):
                    conflicts.add(ref)
                    conflict_reasons[ref].add("EXACT_FORMAL_FINDING_CONFLICT")
        if judgments == {"SUPPORTED", "REFUTED"}:
            conflicts.add(ref)
            positive = {obs for basis in applicable[ref]
                        if basis.proposal.assessment == "SUPPORTED"
                        for obs in origins[basis.assessment_id]}
            negative = {obs for basis in applicable[ref]
                        if basis.proposal.assessment == "REFUTED"
                        for obs in origins[basis.assessment_id]}
            if positive & negative:
                conflict_reasons[ref].add("OPPOSING_INTERPRETATIONS_OF_SHARED_OBSERVATION")
            if not _compatible_epochs(positive | negative, context):
                conflict_reasons[ref].add("OPPOSING_OBSERVATIONS_ACROSS_EPOCHS")
            elif positive != negative or not positive:
                conflict_reasons[ref].add("OPPOSING_CURRENT_MATERIAL")
        if "SUPPORTED" in judgments and ref not in conflicts and item.assessment != "UNRESOLVED":
            grounded.add(ref)
        if ref in conflicts or item.assessment == "UNRESOLVED" or not judgments:
            states[ref] = "UNRESOLVED"
        else:
            states[ref] = next(iter(judgments))

    required = {ref for ref, row in plan.items() if row.proposal.necessity == "NECESSARY"}
    branches: dict[str, set[str]] = defaultdict(set)
    rivals = set()
    for ref, row in plan.items():
        item = row.proposal
        if item.alternative_group is not None:
            branches[item.alternative_group].add(ref)
        if item.premise_role == "RIVAL_EXPLANATION":
            rivals.add(ref)
    if plan and not (required | set().union(*branches.values())):
        reasons.add("NO_REQUIRED_PREMISES")

    structural_issues = bool(reasons)
    possible = causal_scope == "POSSIBLE_CAUSE"
    rival_status = {}
    blocked_rivals = set()
    for ref in sorted(rivals):
        row = plan[ref]
        item = row.proposal
        current = row in applicable[ref] and ref not in conflicts
        explained = current and bool(item.coverage_explanation) and bool(origins[row.assessment_id])
        if states[ref] == "REFUTED" and item.rival_disposition == "REFUTED":
            rival_status[ref] = "REFUTED"
        elif explained and item.rival_disposition == "WEAKENED":
            rival_status[ref] = "WEAKENED"
        elif (
            explained and item.rival_relation == "CO_CONTRIBUTOR"
            and item.rival_disposition == "MAY_COEXIST"
            and causal_scope in {"POSSIBLE_CAUSE", "ACTUAL_FAULT_CONTRIBUTION"}
        ):
            rival_status[ref] = "MAY_COEXIST"
        else:
            rival_status[ref] = "UNRESOLVED"
            blocked_rivals.add(ref)

    def closure(refs: set[str]) -> set[str]:
        result = set(refs)
        pending = list(refs)
        while pending:
            dep = pending.pop()
            new = set(dependencies.get(dep, ())) - result
            result.update(new)
            pending.extend(new)
        return result

    def basis(ref: str) -> list[AssessmentRecord]:
        return [row for row in applicable[ref] if row.proposal.assessment == "SUPPORTED"]

    target_clauses = set(goal.assessment_conjuncts or (goal.question,))

    def rivals_for(branch: str | None) -> set[str]:
        return {
            ref for ref in rivals
            if plan[ref].proposal.alternative_group in {None, branch}
        }

    def branch_gaps(refs: set[str], branch: str | None) -> tuple[set[str], set[str]]:
        gaps, witnesses = set(), set()
        roles = {plan[ref].proposal.premise_role for ref in refs}
        supporting = {ref for ref in refs if ref in grounded}
        if not any(plan[ref].proposal.premise_role == "FACTUAL" for ref in supporting):
            if tier != 2:
                gaps.add("GROUNDED_FACTUAL_PREMISE_REQUIRED")
        if tier in {1, 2} and not target_clauses <= {
            plan[ref].proposal.statement for ref in supporting
            if plan[ref].proposal.conclusion_scope == scope
            and plan[ref].proposal.tier in {None, tier}
            and plan[ref].proposal.premise_role == (
                "FACTUAL" if tier == 1 else "STRUCTURAL"
            )
            and (
                tier == 1
                or any(row.proposal.coverage_explanation or row.proposal.finding_refs
                       for row in basis(ref))
            )
        }:
            gaps.add("TARGET_PREMISE_NOT_SUPPORTED")
        if not _compatible_epochs({
            origin for ref in supporting for row in basis(ref)
            for origin in origins[row.assessment_id]
        }, context):
            gaps.add("JOINT_OBSERVATION_EPOCH_CONFLICT")
        if tier == 3:
            relevant_rivals = rivals_for(branch)
            unresolved_rivals = relevant_rivals & blocked_rivals
            if _CONTINUOUS.search(goal.question) and not any(
                plan[ref].proposal.statement == goal.question for ref in supporting
            ):
                gaps.add("CONTINUOUS_TARGET_COVERAGE_REQUIRED")
            if "STRUCTURAL" not in roles:
                gaps.add("STRUCTURAL_PREMISE_REQUIRED")
            if not any(plan[ref].proposal.premise_role == "MECHANISM_CONDITION"
                       for ref in supporting):
                gaps.add("MECHANISM_CONDITION_NOT_SUPPORTED")
            if not relevant_rivals:
                gaps.add("RIVAL_CHECK_REQUIRED")
            for ref in supporting:
                if (
                    plan[ref].proposal.premise_role != "MECHANISM_WITNESS"
                    or plan[ref].proposal.tier not in {None, 3}
                    or plan[ref].proposal.causal_scope != causal_scope
                    or plan[ref].proposal.alternative_group != branch
                ):
                    continue
                linked = closure(set(dependencies[ref]))
                if not linked <= refs or not {
                    "STRUCTURAL", "MECHANISM_CONDITION",
                } <= {plan[dep].proposal.premise_role for dep in linked}:
                    continue
                prior_sources = {
                    source for dep in linked for row in basis(dep)
                    for source in origins[row.assessment_id]
                }
                for row in basis(ref):
                    item = row.proposal
                    sources = origins[row.assessment_id]
                    if (
                        item.witness_kind and item.coverage_explanation and sources - prior_sources
                        and (item.witness_kind not in {"COMBINATION", "TRANSITION", "PROPAGATION"}
                             or len(sources) >= 2)
                        and (causal_scope != "PRIMARY_CAUSE"
                             or item.relative_contribution and len(sources) >= 2)
                    ):
                        witnesses.add(row.assessment_id)
            if not possible and not witnesses:
                gaps.add("RELATIVE_CONTRIBUTION_WITNESS_REQUIRED" if causal_scope == "PRIMARY_CAUSE"
                         else "ACTUAL_MECHANISM_WITNESS_REQUIRED")
            if unresolved_rivals and (not possible or any(
                states[ref] == "SUPPORTED" and plan[ref].proposal.rival_relation == "DEFEATER"
                for ref in unresolved_rivals
            )):
                gaps.add("MATERIAL_RIVAL_UNRESOLVED")
            if causal_scope == "SOLE_CAUSE":
                gaps.add("EXCLUSIVITY_NOT_ESTABLISHED")
            if causal_scope == "REPAIR_SUFFICIENCY":
                gaps.add("INDEPENDENT_REPAIR_VERIFICATION_REQUIRED")
        return gaps, witnesses

    def logical_requirements(refs: set[str]) -> set[str]:
        return {
            ref for ref in refs
            if plan[ref].proposal.premise_role != "RIVAL_EXPLANATION"
            and (not possible or plan[ref].proposal.premise_role != "MECHANISM_WITNESS")
        }

    global_requirements = logical_requirements(required)
    global_state = (
        _and(tuple(states[ref] for ref in sorted(global_requirements)))
        if global_requirements else "SUPPORTED"
    )
    choices = sorted(branches) if branches else [None]
    branch_states: dict[str, LocalAssessmentJudgment] = {}
    branch_conditions: set[str] = set()
    selected = None
    selected_witnesses: set[str] = set()
    observed_witnesses: set[str] = set()
    complete = False
    branch_conflicts = set()
    conflicts_by_branch: dict[str, set[str]] = {}
    for branch in choices:
        members = branches[branch] if branch is not None else set()
        refs = required | members
        state = (
            _and(tuple(states[ref] for ref in sorted(logical_requirements(members))))
            if branch is not None else "SUPPORTED"
        )
        gaps, witnesses = branch_gaps(refs, branch)
        observed_witnesses.update(witnesses)
        if branch is not None:
            branch_states[branch] = (
                "UNRESOLVED" if state == "SUPPORTED" and tier == 3 and not possible
                and not witnesses else state
            )
        branch_conditions.update(gaps)
        conflicting_members = closure(members | (rivals_for(branch) & blocked_rivals)) & conflicts
        if branch is not None:
            conflicts_by_branch[branch] = conflicting_members
        branch_conflicts.update(conflicting_members)
        if (
            not complete and state == "SUPPORTED" and not gaps
            and global_state == "SUPPORTED"
            and not conflicting_members and not closure(required) & conflicts
        ):
            complete, selected, selected_witnesses = True, branch, witnesses

    blocking = closure(required | (rivals_for(None) & blocked_rivals)) & conflicts
    if not complete and branches and not any(
        state != "REFUTED" and not conflicts_by_branch[branch]
        for branch, state in branch_states.items()
    ):
        blocking |= branch_conflicts
    direct_refutation = {
        ref for ref in required & scoped
        if states[ref] == "REFUTED" and plan[ref].proposal.statement in target_clauses
        and plan[ref].proposal.conclusion_scope == scope
        and plan[ref].proposal.tier in {None, tier}
        and (tier != 3 or plan[ref].proposal.causal_scope == causal_scope)
        and plan[ref].proposal.premise_role in {"FACTUAL", "STRUCTURAL", "MECHANISM_CONDITION"}
    }
    required_result = {
        ref for ref in required if plan[ref].proposal.premise_role != "RIVAL_EXPLANATION"
    }
    if any(states[ref] != "SUPPORTED" for ref in required_result) and not complete:
        reasons.add("REQUIRED_PREMISES_NOT_SUPPORTED")
    if branches and not complete:
        reasons.add("CANDIDATE_BRANCHES_REFUTED" if all(
            state == "REFUTED" for state in branch_states.values()
        ) else "NO_COMPLETE_MECHANISM_BRANCH")
    if not complete:
        reasons.update(branch_conditions)
    if blocking:
        reasons.add("MATERIAL_CONFLICT")
    relevant_positive = grounded & closure(required | set().union(*branches.values())) - rivals
    if not relevant_positive:
        reasons.add("NO_RELEVANT_POSITIVE_GROUNDING")

    if blocking or not context.assignment_applicable:
        status = "UNDETERMINED"
    elif direct_refutation and not structural_issues:
        status = "REFUTED"
    elif complete and not structural_issues:
        status = "SUPPORTED"
    elif relevant_positive:
        status = "PROVISIONAL"
    else:
        status = "UNDETERMINED"
    basis_refs = (
        {row.assessment_id for ref in direct_refutation for row in applicable[ref]
         if row.proposal.assessment == "REFUTED"} if status == "REFUTED" else
        {row.assessment_id for ref in relevant_positive for row in basis(ref)}
    )
    if status == "SUPPORTED":
        selected_refs = closure(required | branches.get(selected or "", set()))
        basis_refs = {row.assessment_id for ref in selected_refs for row in basis(ref)}
        basis_refs.update(selected_witnesses)
        basis_refs.update(
            row.assessment_id for ref in rivals_for(selected) - blocked_rivals
            for row in applicable[ref]
        )
    # Only live branches contribute acquisition targets. Their local state can
    # still be displayed for audit after a different branch becomes sufficient.
    viable_branches = (
        {selected} if complete else
        {branch for branch, state in branch_states.items() if state != "REFUTED"}
    )
    live_members = {
        ref for branch in viable_branches if branch is not None for ref in branches[branch]
    }
    live_rivals = rivals_for(None) | {
        ref for branch in viable_branches for ref in rivals_for(branch)
    }
    if possible:
        live_rivals = {
            ref for ref in live_rivals
            if plan[ref].proposal.rival_relation == "DEFEATER"
        }
    relevant = closure(logical_requirements(required | live_members) | live_rivals) | blocking
    live_witnesses = {
        row.premise_id for ref in observed_witnesses if (row := seen.get(ref)) is not None
    }
    investigation_refs = {
        ref for ref in relevant if (
            ref in blocking or ref in live_rivals and ref in blocked_rivals
            or ref not in rivals and states[ref] == "UNRESOLVED"
            or ref not in rivals and plan[ref].proposal.premise_role == "MECHANISM_WITNESS"
            and not possible and ref not in live_witnesses and states[ref] != "REFUTED"
        )
    }
    branch_refutations = {
        ref for branch, state in branch_states.items() if state == "REFUTED"
        for ref in branches[branch] if states[ref] == "REFUTED"
    } if not complete else set()
    return GoalAssessment(
        case_id=goal.case_id, goal_id=goal.goal_id, assignment_ref=assignment.assignment_ref,
        rule_version=ASSESSMENT_RULE_VERSION,
        parent_goal_ref=goal.parent_goal_ref, diagnosis_revision=goal.diagnosis_revision,
        scope_revision=context.scope_revision, statement=goal.question,
        tier=tier, scope=scope, causal_scope=causal_scope,
        status=status, plan_revision=max((row.plan_revision for row in records), default=0),
        plan_assessment_refs=tuple(sorted(row.assessment_id for row in plan.values())),
        applicable_assessment_refs=tuple(sorted(
            row.assessment_id for rows in applicable.values() for row in rows
        )),
        basis_assessment_refs=tuple(sorted(basis_refs)),
        observation_times=dict(sorted(context.observation_times.items())),
        observation_epochs=dict(sorted(context.observation_epochs.items())),
        material_observation_refs=dict(sorted({**context.spans, **context.evidence}.items())),
        excluded_assessments=dict(sorted(excluded.items())),
        premise_states=dict(sorted(states.items())),
        supported_required_refs=tuple(sorted(ref for ref in required_result
                                             if states[ref] == "SUPPORTED")),
        refuted_required_refs=tuple(sorted(ref for ref in required_result
                                           if states[ref] == "REFUTED")),
        unresolved_required_refs=tuple(sorted(ref for ref in required_result
                                              if states[ref] == "UNRESOLVED")),
        relevant_premise_refs=tuple(sorted(relevant | branch_refutations)),
        investigation_premise_refs=tuple(sorted(investigation_refs)),
        branch_states=branch_states, selected_branch=selected,
        witness_refs=tuple(sorted(selected_witnesses if complete else observed_witnesses)),
        rival_status=rival_status,
        current_conflict_refs=tuple(sorted(conflicts)),
        blocking_conflict_refs=tuple(sorted(blocking)),
        conflict_reasons={
            ref: tuple(sorted(items)) for ref, items in sorted(conflict_reasons.items())
        },
        formal_basis=dict(sorted(formal_basis.items())), reason_codes=tuple(sorted(reasons)),
        limitations=(
            "Agent semantic correspondence, causal interpretation and open-world plan coverage.",
            "Formal verdicts and action authorization follow their independent contracts.",
        ),
    )
