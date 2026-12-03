"""Host authority boundary for issuing assignments and admitting verification plans.

Host callers supply authoritative Case, Assignment, and budget state.
The planner supplies structurally validated evaluation candidates.
Persistence of assignment + budget reservation must be transactionally designed
when the project adopts a database-backed Host.
"""

import json
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
from ipaddress import ip_address
from typing import Literal

from pydantic import ValidationError

from anthill.case.budget import BudgetLedger
from anthill.case.orchestration.assessment_projection import (
    compatible_premise_dependency,
    premise_addresses_scope,
)
from anthill.case.policies.permissions import ReadPermissionPolicy
from anthill.case.references import ReferenceIssue, require_reference
from anthill.contracts.case import CaseRecord
from anthill.contracts.claims import AtomicClaim
from anthill.contracts.enums import (
    BudgetResource,
    CaseStatus,
    ObjectType,
    PredicateName,
    PrefixQuerySemantics,
)
from anthill.contracts.errors import (
    BudgetExceeded,
    ContractViolation,
    PermissionDenied,
    UnsupportedCapability,
)
from anthill.contracts.evidence import EvaluationContext, EvidenceRecord
from anthill.contracts.goals import (
    AssessmentPremise,
    AssessmentRecord,
    ClaimProposal,
    CliCaptureAccess,
    DirectAssessment,
    EvaluateAction,
    LocalBudgetGrant,
    ResourceQuota,
    VerificationAssignment,
    VerificationGoal,
    VerificationReferenceIssue,
)
from anthill.contracts.network import READ_CLI, ReadRequest, ReadScope, bgp_route_selection
from anthill.contracts.scopes import InvestigationScope, InvestigationTarget
from anthill.evidence.coverage import observed_absence_domain
from anthill.network.capabilities import (
    READ_BGP_PEER,
    READ_BGP_ROUTE,
    READ_DEVICE_CONFIG,
    READ_IP_ROUTE,
    READ_VRRP_STATUS,
)
from anthill.network.derivation import policy_binding_relation
from anthill.verification.args import ExistsArgs, PredicateArgs, RelationExistsArgs
from anthill.verification.checkers.runtime import resolve_policy_profile
from anthill.verification.extended_support import binding_support
from anthill.verification.objects import (
    BgpPeerIdentity,
    BgpRouteIdentity,
    IncompleteObjectIdentity,
    ObjectIdentity,
    ObjectSchemaRegistry,
    RoutingPolicyIdentity,
    investigation_selectors,
)
from anthill.verification.predicates import PredicateSpec
from anthill.verification.requirements import (
    EvidenceQueryOption,
    EvidenceRequirementPlan,
    EvidenceRequirementResolver,
    MissingRequirementRule,
    RequirementResolution,
)
from anthill.verification.semantics import ProfileResolution, SemanticsProfileRegistry


def issue_verification_assignment(
    *,
    goal: VerificationGoal,
    case: CaseRecord,
    requested_scope: InvestigationScope,
    active_scope: InvestigationScope,
    granted_scope: InvestigationScope,
    requested_operations: Collection[str],
    host_authorized_operations: Collection[str],
    installed_operations: Collection[str],
    case_budget: BudgetLedger,
    quotas: Mapping[BudgetResource, int],
    assignment_ref: str,
    authorization_ref: str,
    budget_lease_ref: str,
    now: datetime,
    deadline: datetime,
    wall_time_seconds: int,
    observation_operations: Collection[str] = (),
    allow_decisive_claims: bool = True,
    allow_normalized_config: bool = False,
    cli_capture_commands: dict[str, dict[str, CliCaptureAccess]] | None = None,
) -> VerificationAssignment:
    """Host chooses an attenuated scope and operations, then reserves local budget.

    v1 refinement is exact selector containment. For a broader selector language,
    replace this with an explicit proven subsumption relation, never treat None
    as an ANY wildcard. Callers must persist the returned assignment to a trusted
    authority store and enforce its ref at every actual network read.
    """
    if case.case_id != goal.case_id:
        raise PermissionDenied("goal belongs to another case")
    if requested_scope.scope_id != goal.requested_scope_ref:
        raise ContractViolation("requested scope reference mismatch")
    if any(s.case_id != goal.case_id for s in (requested_scope, active_scope, granted_scope)):
        raise PermissionDenied("scope belongs to a different case")
    if any(not requested_scope.admits(target) for target in granted_scope.targets):
        raise PermissionDenied("granted scope widens requested scope")
    if any(not active_scope.admits(target) for target in granted_scope.targets):
        raise PermissionDenied("granted scope widens active Host scope")
    if not set(granted_scope.path_refs).issubset(requested_scope.path_refs):
        raise PermissionDenied("granted path widens requested scope")
    if not set(granted_scope.path_refs).issubset(active_scope.path_refs):
        raise PermissionDenied("granted path widens active Host scope")
    if not granted_scope.devices.issubset(case.task.readable_devices):
        raise PermissionDenied("scope contains unreadable devices")
    if granted_scope.devices.intersection(case.task.denied_read_devices):
        raise PermissionDenied("scope contains denied devices")
    if not set(requested_operations).issubset(installed_operations):
        raise UnsupportedCapability("goal requested unknown operations")
    if not set(requested_operations).issubset(host_authorized_operations):
        raise PermissionDenied("goal requested unauthorized operations")
    if (
        not isinstance(wall_time_seconds, int)
        or isinstance(wall_time_seconds, bool)
        or wall_time_seconds <= 0
    ):
        raise ContractViolation("wall_time_seconds must be positive integer")
    if not quotas or any(
        not isinstance(r, BudgetResource) or not isinstance(v, int) or isinstance(v, bool) or v <= 0
        for r, v in quotas.items()
    ):
        raise ContractViolation("quota values must be positive integers")

    observable = (
        frozenset(observation_operations) & frozenset(installed_operations)
        & frozenset(host_authorized_operations) & case.task.allowed_operations
    ) - case.task.denied_operations
    cli_capture_commands = dict(cli_capture_commands or {})
    if any(
        not requested_scope.admits(InvestigationTarget(device=device))
        or not active_scope.admits(InvestigationTarget(device=device))
        for device in cli_capture_commands
    ):
        raise PermissionDenied("CLI_CAPTURE_OUTSIDE_PARENT_SCOPE")
    grant = VerificationAssignment(
        assignment_ref=assignment_ref,
        goal=goal,
        granted_scope=granted_scope,
        allowed_operations=frozenset(requested_operations),
        observation_operations=observable,
        cli_capture_commands=cli_capture_commands,
        normalized_config_devices=(
            frozenset(device for device in granted_scope.devices
                      if active_scope.admits(InvestigationTarget(device=device)))
            if allow_normalized_config and READ_DEVICE_CONFIG in observable
            else frozenset()
        ),
        allow_decisive_claims=allow_decisive_claims,
        authorization_ref=authorization_ref,
        budget=LocalBudgetGrant(
            lease_ref=budget_lease_ref,
            quotas=tuple(ResourceQuota(resource=r, limit=v) for r, v in quotas.items()),
            wall_time_seconds=wall_time_seconds,
            deadline_at=deadline,
        ),
        issued_at=now,
        expires_at=deadline,
    )
    # BudgetLedger.reserve is authoritative for remaining numerical quota.
    # The Host must serialize this with issuance/persistence under one transaction.
    case_budget.reserve(budget_lease_ref, dict(quotas))
    return grant


@dataclass(frozen=True, slots=True)
class AdmissionIssue:
    code: str
    reason: str
    index: int | None = None
    missing_keys: tuple[str, ...] = ()
    reference_issue: VerificationReferenceIssue | None = None


@dataclass(frozen=True, slots=True)
class AdmittedClaim:
    index: int
    claim_id: str
    proposal: ClaimProposal
    evaluation: EvaluationContext
    evidence_plan: EvidenceRequirementPlan
    semantic_confirmation_pending: bool = False


@dataclass(frozen=True, slots=True)
class DuplicateClaim:
    index: int
    claim_id: str
    first_index: int
    proposal: ClaimProposal
    code: Literal["DEDUPLICATED"] = "DEDUPLICATED"


@dataclass(frozen=True, slots=True)
class PlanAdmissionResult:
    goal_id: str | None = None
    accepted: tuple[AdmittedClaim, ...] = ()
    rejected: tuple[AdmissionIssue, ...] = ()
    blocked: tuple[AdmissionIssue, ...] = ()
    deduplicated: tuple[DuplicateClaim, ...] = ()
    accepted_assessments: tuple[AssessmentRecord, ...] = ()
    accepted_assessment_indices: tuple[int, ...] = ()
    rejected_assessments: tuple[AdmissionIssue, ...] = ()
    plan_error: AdmissionIssue | None = None


def stable_claim_id(case_id: str, claim: AtomicClaim) -> str:
    """Derive an identity from the Case and an already normalized claim."""
    payload = json.dumps(
        [case_id, claim.model_dump(mode="json")],
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    return "claim:" + sha256(payload.encode("utf-8")).hexdigest()


def stable_assessment_id(
    case_id: str, goal_id: str, assignment_ref: str, proposal: AssessmentPremise,
    *, direct_goal_answer: bool = False,
) -> str:
    """Derive a deterministic Host-owned identity for an admitted AssessmentPremise."""
    payload = json.dumps(
        [
            case_id, goal_id, assignment_ref,
            proposal.model_dump(mode="json", exclude=(
                {"basis_refs"} if proposal.unresolved_conditions else {"basis_refs", "unresolved_conditions"}
            )),
            *([True] if direct_goal_answer else []),
        ],
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    return "assess:" + sha256(payload.encode("utf-8")).hexdigest()


def stable_premise_id(assignment: VerificationAssignment, proposal: AssessmentPremise) -> str:
    """Bind exact assertion identity independently of its changing evidence and judgment."""
    identity = (
        assignment.assignment_ref, assignment.goal.goal_id, proposal.statement,
        proposal.conclusion_scope, proposal.premise_role,
        proposal.causal_scope, proposal.rival_relation,
        *((proposal.causal_link.source_ref, proposal.causal_link.target_ref)
          if proposal.causal_link is not None else ()),
    )
    return "premise:" + sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()


def admit_verification_plan(
    action: EvaluateAction,
    *,
    assignment_ref: str,
    assignments: Mapping[str, VerificationAssignment],
    revoked_assignment_refs: Collection[str],
    case: CaseRecord,
    diagnosis_revision: int,
    active_scope: InvestigationScope,
    now: datetime,
    case_budget: BudgetLedger,
    permissions: ReadPermissionPolicy,
    checker_ids: Collection[str],
    resolver: EvidenceRequirementResolver,
    evaluation_for: Callable[[AtomicClaim], EvaluationContext],
    available_evidence: Iterable[EvidenceRecord] = (),
    evidence_for: Callable[
        [ObjectIdentity, PredicateArgs, EvaluationContext], Iterable[EvidenceRecord]
    ] | None = None,
    parser_version: str | None = None,
    profiles: SemanticsProfileRegistry | None = None,
    approved_parsers: frozenset[str] = frozenset(),
    known_claim_ids: Mapping[str, str] | None = None,
    dependency_issue: Callable[[int, str, ClaimProposal], AdmissionIssue | None] | None = None,
    can_reuse: Callable[[str, EvaluationContext], bool] | None = None,
    lease_usage: Mapping[BudgetResource, int] | None = None,
    has_span: Callable[[str], bool] | None = None,
    available_span_refs: Collection[str] | None = None,
    available_finding_ids: Collection[str] | None = None,
    available_interpretation_refs: Collection[str] | None = None,
    grounded_interpretation_refs: Collection[str] | None = None,
    assessment_history: tuple[AssessmentRecord, ...] = (),
    resolve_assessment_evidence: Callable[[str, str], None] | None = None,
    resolve_assessment_span: Callable[[str, str], None] | None = None,
    assessment_finding_check: Callable[[AssessmentPremise], bool] | None = None,
    assessment_span_basis: Callable[[str], bool] | None = None,
    assessment_window: Callable[[str], str] | None = None,
    delivered_evidence_refs: Collection[str] | None = None,
    delivered_finding_claims: Mapping[str, AtomicClaim] | None = None,
    interpretation_span_refs: Mapping[str, Collection[str]] | None = None,
    interpretation_basis_digests: Mapping[str, str] | None = None,
    available_knowledge_refs: Collection[str] | None = None,
) -> PlanAdmissionResult:
    """Process an Agent proposal using Host-owned assignment, context, and registries.

    The assignment ref is selected by the Host session. The mapping, revocations,
    diagnosis revision and evaluation callback must come from authoritative state.
    Budget is inspected against the existing reservation lease. Execution must
    recheck and account for resources through the Host and Gateway.
    """
    assignment = assignments.get(assignment_ref)
    issue = _check_assignment(
        assignment_ref,
        assignment,
        revoked_assignment_refs,
        case,
        active_scope,
        diagnosis_revision,
        now,
    )
    if issue is not None:
        return PlanAdmissionResult(plan_error=issue)
    assert assignment is not None

    accepted: list[AdmittedClaim] = []
    pending_budget: list[AdmittedClaim] = []
    rejected: list[AdmissionIssue] = []
    blocked: list[AdmissionIssue] = []
    duplicates: list[DuplicateClaim] = []
    seen: dict[str, AdmittedClaim] = {}
    default_evidence = tuple(available_evidence)
    goal = assignment.goal
    allowed_refs = goal.plan_addressable_refs

    for index, proposal in enumerate(action.claims):
        try:
            subject, spec, args = resolver.validate_claim(proposal.claim)
            claim = _normalize_claim(proposal.claim, subject, args.model_dump(mode="python"))
            key = stable_claim_id(case.case_id, claim)
            proposal = ClaimProposal.model_validate(
                {
                    "claim": claim,
                    "role": (
                        "AUXILIARY" if proposal.role == "DECISIVE"
                        and (
                            not assignment.allow_decisive_claims or goal.causal_scope is not None
                        ) else proposal.role
                    ),
                    "relevance": proposal.relevance,
                    "addresses_refs": proposal.addresses_refs,
                    "requires_true": proposal.requires_true,
                }
            )
        except IncompleteObjectIdentity as exc:
            rejected.append(
                AdmissionIssue(
                    "INCOMPLETE_OBJECT_IDENTITY", str(exc), index, tuple(sorted(exc.missing_keys))
                )
            )
            continue
        except (ContractViolation, ValueError) as exc:
            rejected.append(AdmissionIssue("INVALID_CLAIM", _error_reason(exc), index))
            continue

        if invalid_refs := tuple(sorted(set(proposal.addresses_refs) - allowed_refs)):
            rejected.append(
                AdmissionIssue(
                    "INVALID_GOAL_REFERENCE",
                    "Use an assigned hypothesis or critical unknown in allowed_addresses_refs.",
                    index,
                    reference_issue=VerificationReferenceIssue(
                        field=f"action.claims[{index}].addresses_refs",
                        code="INVALID_GOAL_REFERENCE",
                        invalid_refs=invalid_refs,
                        reference_source="allowed_addresses_refs in the Verifier input",
                    ),
                )
            )
            continue

        if dependency_issue and (dependency := dependency_issue(index, key, proposal)):
            rejected.append(dependency)
            continue

        target = _investigation_target(claim)
        evaluation = evaluation_for(claim)
        if target_issue := claim_target_issue(
            claim, target, case, assignment, active_scope, evaluation, default_evidence,
            approved_parsers,
        ):
            (rejected if target_issue.code == "INVALID_CLAIM" else blocked).append(
                AdmissionIssue(target_issue.code, target_issue.reason, index)
            )
            continue
        assert target is not None

        if isinstance(subject, BgpRouteIdentity) and isinstance(args, ExistsArgs):
            selection = bgp_route_selection(subject.table)
            if args.selection != selection:
                reason = (
                    f"{subject.table} supports selection={selection}, "
                    f"but the claim requested selection={args.selection}."
                )
                rejected.append(AdmissionIssue(
                    "ROUTE_SELECTION_UNSUPPORTED", reason, index,
                    reference_issue=VerificationReferenceIssue(
                        field=f"action.claims[{index}].claim.args.selection",
                        code="ROUTE_SELECTION_UNSUPPORTED", invalid_refs=(args.selection,),
                        reference_source=reason,
                    ),
                ))
                continue

        previous = seen.get(key)
        if previous is not None:
            if set(previous.proposal.requires_true) != set(proposal.requires_true):
                rejected.append(AdmissionIssue(
                    "INVALID_OBLIGATION_DEPENDENCY",
                    "Duplicate claims must agree on obligation dependencies.",
                    index,
                ))
                continue
            duplicates.append(DuplicateClaim(index, previous.claim_id, previous.index, proposal))
            continue

        if spec.checker_id not in checker_ids:
            blocked.append(
                AdmissionIssue(
                    "CHECKER_UNAVAILABLE", f"Checker {spec.checker_id} is not installed.", index
                )
            )
            continue
        evidence = (
            tuple(evidence_for(subject, args, evaluation)) if evidence_for else default_evidence
        )
        semantic_issue = None
        if spec.semantic_model is not None:
            resolution = _semantic_preflight(
                spec, subject, evaluation, profiles, evidence,
                case_id=case.case_id,
                parsers=(
                    approved_parsers if parser_version is None
                    else approved_parsers & {parser_version}
                ),
            )
            if (profile := resolution.profile) is not None:
                evaluation = evaluation.model_copy(update={
                    "semantics_profile_id": profile.profile_id,
                    "semantics_profile_digest": profile.digest,
                })
            elif resolution.reason_code != "PLATFORM_VERSION_UNCONFIRMED":
                semantic_issue = AdmissionIssue(
                    resolution.reason_code or "SEMANTIC_PROFILE_UNAVAILABLE",
                    resolution.detail or "No applicable semantic profile.",
                    index,
                )

        try:
            preview = resolver.preview(
                RequirementResolution(
                    claim,
                    subject,
                    args,
                    evaluation,
                    case.case_id,
                    evidence,
                    parser_version,
                    resolver.capabilities,
                )
            )
        except MissingRequirementRule as exc:
            blocked.append(AdmissionIssue("REQUIREMENT_RULE_UNAVAILABLE", str(exc), index))
            continue
        if preview.unimplemented:
            blocked.append(
                AdmissionIssue(
                    "REQUIREMENT_RULE_UNAVAILABLE",
                    preview.unresolved_reason or "Evidence requirement is unimplemented.",
                    index,
                )
            )
            continue

        usable_evidence = preview.has_proof_inputs
        if semantic_issue is not None and not usable_evidence:
            blocked.append(semantic_issue)
            continue
        options = []
        query_issues = []
        if not usable_evidence:
            for option in preview.query_options:
                if issue := _option_issue(option, target, case, assignment, permissions, resolver):
                    query_issues.append(issue)
                else:
                    options.append(option)
        if not usable_evidence and not options:
            issue = query_issues[0] if query_issues else AdmissionIssue(
                "CAPABILITY_UNAVAILABLE",
                preview.unresolved_reason or "No usable evidence or supported read path.",
            )
            blocked.append(AdmissionIssue(issue.code, issue.reason, index))
            continue
        reusable = can_reuse is not None and can_reuse(key, evaluation)
        resources = (BudgetResource.VERIFY_STEP,)
        if not usable_evidence:
            resources += (BudgetResource.NETWORK_READ,)
        if not reusable and not _budget_covers(
            assignment, case_budget, resources, pending_budget, options, lease_usage,
        ):
            blocked.append(
                AdmissionIssue(
                    "BUDGET_EXCEEDED", "The active assignment lease has insufficient quota.", index
                )
            )
            continue

        # Only accepted candidates enter the normal Resolver interface.
        plan = resolver.resolve(
            claim,
            evaluation,
            case_id=case.case_id,
            evidence=evidence,
            parser_version=parser_version,
        )
        plan = plan.model_copy(
            update={"query_options": [option for option in plan.query_options if option in options]}
        )
        claim_id = known_claim_ids.get(key, key) if known_claim_ids is not None else key
        admitted = AdmittedClaim(
            index, claim_id, proposal, evaluation, plan,
            spec.semantic_model is not None and evaluation.semantics_profile_id is None,
        )
        accepted.append(admitted)
        if not reusable:
            pending_budget.append(admitted)
        seen[key] = admitted

    accepted_items, rejected_assessments = _admit_assessments(
        action.assessments,
        history=assessment_history,
        resolve_evidence=resolve_assessment_evidence,
        resolve_span=resolve_assessment_span,
        finding_check=assessment_finding_check,
        span_basis=assessment_span_basis,
        assessment_window=assessment_window,
        delivered_evidence_refs=delivered_evidence_refs,
        delivered_finding_claims=delivered_finding_claims,
        interpretation_span_refs=interpretation_span_refs,
        interpretation_basis_digests=interpretation_basis_digests or {},
        assignment=assignment,
        case=case,
        diagnosis_revision=diagnosis_revision,
        active_scope=active_scope,
        now=now,
        default_evidence=default_evidence,
        has_span=has_span,
        available_span_refs=available_span_refs,
        available_finding_ids=available_finding_ids,
        available_interpretation_refs=available_interpretation_refs,
        grounded_interpretation_refs=grounded_interpretation_refs,
        available_knowledge_refs=available_knowledge_refs,
    )

    return PlanAdmissionResult(
        goal_id=goal.goal_id,
        accepted=tuple(accepted),
        rejected=tuple(rejected),
        blocked=tuple(blocked),
        deduplicated=tuple(duplicates),
        accepted_assessments=tuple(row for _, row in accepted_items),
        accepted_assessment_indices=tuple(index for index, _ in accepted_items),
        rejected_assessments=rejected_assessments,
    )


def _admit_assessments(
    candidates: list[DirectAssessment | AssessmentPremise | VerificationReferenceIssue],
    *,
    history: tuple[AssessmentRecord, ...],
    resolve_evidence: Callable[[str, str], None] | None,
    resolve_span: Callable[[str, str], None] | None,
    finding_check: Callable[[AssessmentPremise], bool] | None,
    span_basis: Callable[[str], bool] | None,
    assessment_window: Callable[[str], str] | None,
    delivered_evidence_refs: Collection[str] | None,
    delivered_finding_claims: Mapping[str, AtomicClaim] | None,
    interpretation_span_refs: Mapping[str, Collection[str]] | None,
    interpretation_basis_digests: Mapping[str, str],
    assignment: VerificationAssignment,
    case: CaseRecord,
    diagnosis_revision: int,
    active_scope: InvestigationScope,
    now: datetime,
    default_evidence: tuple[EvidenceRecord, ...],
    has_span: Callable[[str], bool] | None,
    available_span_refs: Collection[str] | None,
    available_finding_ids: Collection[str] | None,
    available_interpretation_refs: Collection[str] | None,
    grounded_interpretation_refs: Collection[str] | None,
    available_knowledge_refs: Collection[str] | None,
) -> tuple[tuple[tuple[int, AssessmentRecord], ...], tuple[AdmissionIssue, ...]]:
    """Admit open AssessmentPremise items under Host authority and epistemic isolation."""
    if not candidates:
        return (), ()

    goal = assignment.goal
    allowed_refs = goal.plan_addressable_refs
    case_evidence = {
        record.evidence_id: record for record in default_evidence
        if record.case_id == case.case_id
    }
    delivered_evidence_ids = set(delivered_evidence_refs or ())
    delivered_claims = delivered_finding_claims or {}
    previous = {row.premise_id: row for row in history if row.premise_id is not None}
    known_assessments = {row.assessment_id: row for row in history}
    revision = max((row.plan_revision for row in history), default=0)
    finding_ids = set(available_finding_ids or ())
    interp_ids = set(available_interpretation_refs or ())
    interpretation_spans = interpretation_span_refs or {}
    grounded_interps = set(grounded_interpretation_refs or ()) | interpretation_spans.keys()
    knowledge_ids = set(available_knowledge_refs or ())

    def _span_valid(ref: str) -> bool:
        if has_span is not None:
            return has_span(ref)
        if available_span_refs is not None:
            return ref in available_span_refs
        return False

    accepted: list[tuple[int, AssessmentRecord]] = []
    rejected: list[AdmissionIssue] = []

    batch_premises: dict[str, str] = {}
    for index, candidate in enumerate(candidates):
        if isinstance(candidate, VerificationReferenceIssue):
            rejected.append(AdmissionIssue(
                candidate.code, candidate.reference_source, index, reference_issue=candidate,
            ))
            continue
        direct = isinstance(candidate, DirectAssessment)
        if isinstance(candidate, DirectAssessment):
            item = AssessmentPremise(
                statement=goal.question,
                conclusion_scope=goal.assessment_scope, causal_scope=goal.causal_scope,
                addresses_refs=tuple(sorted(allowed_refs))[:8],
                **candidate.model_dump(),
            )
        else:
            item = candidate
            if item.conclusion_scope is None and goal.assessment_scope is not None:
                item = item.model_copy(update={"conclusion_scope": goal.assessment_scope})
        item = item.model_copy(update={
            "requires_premise_refs": tuple(dict.fromkeys(
                batch_premises.get(ref, ref) for ref in item.requires_premise_refs
            )),
        })
        if not direct and item.finding_claim is None and item.finding_refs and all(
            ref in delivered_claims for ref in item.finding_refs
        ):
            assertion = delivered_claims[item.finding_refs[0]]
            if all(delivered_claims[ref] == assertion for ref in item.finding_refs):
                item = item.model_copy(update={"finding_claim": assertion})

        refs = item.basis_refs
        if refs:
            cited_evidence = tuple(
                ref for ref in refs
                if ref in delivered_evidence_ids or ref in case_evidence or ref.startswith("ev:")
            )
            cited_findings = tuple(ref for ref in refs if ref in delivered_claims)
            cited_spans = tuple(ref for ref in refs if ref.startswith("span:"))
            cited_interpretations = tuple(ref for ref in refs if ref in interp_ids)
            cited_knowledge = tuple(ref for ref in refs if ref in knowledge_ids)
            resolved = {
                *cited_evidence, *cited_findings, *cited_spans, *cited_interpretations,
                *cited_knowledge,
            }
            item = item.model_copy(update={
                "evidence_refs": tuple(dict.fromkeys((*item.evidence_refs, *cited_evidence))),
                "finding_refs": tuple(dict.fromkeys((*item.finding_refs, *cited_findings))),
                "span_refs": tuple(dict.fromkeys((*item.span_refs, *cited_spans))),
                "interpretation_refs": tuple(dict.fromkeys(
                    (*item.interpretation_refs, *cited_interpretations)
                )),
                "knowledge_refs": tuple(dict.fromkeys((*item.knowledge_refs, *cited_knowledge))),
                "basis_refs": tuple(ref for ref in refs if ref not in resolved),
            })

        if direct:
            prior = next((row for row in reversed(previous.values()) if row.direct_goal_answer),
                         None)
            premise_id = prior.premise_id if prior and prior.premise_id else (
                "premise:" + sha256(f"{assignment.assignment_ref}:direct-goal".encode()).hexdigest()
            )
        else:
            premise_id = stable_premise_id(assignment, item)
            prior = previous.get(premise_id)
        if not direct and any(
            not row.direct_goal_answer
            and row.proposal.statement == item.statement
            and row.proposal.conclusion_scope == item.conclusion_scope
            and row.premise_id != premise_id
            for row in previous.values()
        ):
            rejected.append(AdmissionIssue(
                "PREMISE_IDENTITY_CHANGED",
                "Preserve the premise role and rival relation.",
                index,
            ))
            continue
        pending = list(item.requires_premise_refs)
        visited: set[str] = set()
        cyclic = False
        while pending:
            ref = pending.pop()
            if ref == premise_id:
                cyclic = True
                break
            if ref in visited or ref not in previous:
                continue
            visited.add(ref)
            pending.extend(previous[ref].proposal.requires_premise_refs)
        if (
            set(item.requires_premise_refs) - previous.keys()
            or cyclic
            or any(
                not compatible_premise_dependency(goal, item, previous[ref].proposal)
                for ref in item.requires_premise_refs
            )
        ):
            rejected.append(AdmissionIssue(
                "INVALID_PREMISE_DEPENDENCY",
                "Use a compatible admitted premise ID or assessments[n] for an earlier admitted item in this batch. Dependencies must be acyclic.",
                index,
            ))
            continue
        if item.causal_link is not None:
            link = item.causal_link
            symptoms = {symptom.symptom_id for symptom in case.task.goal.symptoms}
            if link.source_ref not in goal.hypothesis_refs or link.target_ref not in symptoms:
                rejected.append(AdmissionIssue(
                    "INVALID_CAUSAL_ENDPOINT",
                    "A causal link must connect an assigned hypothesis to a reported Case symptom.",
                    index,
                ))
                continue
            if link.source_ref not in item.addresses_refs or not (
                assignment.allow_decisive_claims
                or goal.causal_scope == "ACTUAL_FAULT_CONTRIBUTION"
            ):
                rejected.append(AdmissionIssue(
                    "CAUSAL_LINK_NOT_AUTHORIZED",
                    "Address the assigned hypothesis in an actual-fault investigation or an assignment with decisive authority.",
                    index,
                ))
                continue

        if invalid_refs := tuple(sorted(set(item.addresses_refs) - allowed_refs)):
            rejected.append(
                AdmissionIssue(
                    "INVALID_GOAL_REFERENCE",
                    "Use an assigned hypothesis or critical unknown in allowed_addresses_refs.",
                    index,
                    reference_issue=VerificationReferenceIssue(
                        field=f"action.assessments[{index}].addresses_refs",
                        code="INVALID_GOAL_REFERENCE",
                        invalid_refs=invalid_refs,
                        reference_source="allowed_addresses_refs in the Verifier input",
                    ),
                )
            )
            continue

        if not direct and not premise_addresses_scope(goal, item):
            rejected.append(AdmissionIssue(
                "PREMISE_SCOPE_MISMATCH",
                "For a narrower scope, identify the assigned obligation in addresses_refs.",
                index,
            ))
            continue
        try:
            field = f"action.assessments[{index}].span_refs"
            for ref in item.span_refs:
                if resolve_span is not None:
                    resolve_span(ref, field)
                else:
                    require_reference("EVIDENCE_SPAN", field, ref, exists=_span_valid(ref))
            field = f"action.assessments[{index}].evidence_refs"
            for ref in item.evidence_refs:
                if resolve_evidence is not None:
                    resolve_evidence(ref, field)
                else:
                    require_reference(
                        "EVIDENCE", field, ref, exists=ref in case_evidence,
                        delivered=ref in delivered_evidence_ids,
                    )
        except ReferenceIssue as exc:
            guidance = (
                "Use Evidence or spans delivered within this assignment. A prior Assessment "
                "or a graph reference does not grant access to its underlying sources. "
                "Submit an independently grounded local judgment or report the remaining gap."
                if exc.code == "EVIDENCE_OUTSIDE_SCOPE" else exc.guidance
            )
            rejected.append(AdmissionIssue(
                exc.code, guidance, index,
                reference_issue=VerificationReferenceIssue(
                    field=exc.field, code=exc.code, invalid_refs=(exc.ref,),
                    reference_source=guidance,
                ),
            ))
            continue

        if invalid_findings := tuple(sorted(set(item.finding_refs) - finding_ids)):
            rejected.append(
                AdmissionIssue(
                    "INVALID_FINDING_REFERENCE",
                    "Finding references must be current and applicable in the current Case.",
                    index,
                    reference_issue=VerificationReferenceIssue(
                        field=f"action.assessments[{index}].finding_refs",
                        code="INVALID_FINDING_REFERENCE",
                        invalid_refs=invalid_findings,
                        reference_source="current applicable VerificationFindings in this Case",
                    ),
                )
            )
            continue

        if undelivered := tuple(sorted(set(item.finding_refs) - delivered_claims.keys())):
            rejected.append(AdmissionIssue(
                "FINDING_NOT_DELIVERED",
                "Cite a current Finding delivered in context.finding_summary or progress.findings.",
                index,
                reference_issue=VerificationReferenceIssue(
                    field=f"action.assessments[{index}].finding_refs",
                    code="FINDING_NOT_DELIVERED", invalid_refs=undelivered,
                    reference_source="delivered context.finding_summary or progress.findings",
                ),
            ))
            continue

        if invalid_interps := tuple(sorted(set(item.interpretation_refs) - interp_ids)):
            rejected.append(
                AdmissionIssue(
                    "INVALID_INTERPRETATION_REFERENCE",
                    "Interpretation references must exist in the current Case.",
                    index,
                    reference_issue=VerificationReferenceIssue(
                        field=f"action.assessments[{index}].interpretation_refs",
                        code="INVALID_INTERPRETATION_REFERENCE",
                        invalid_refs=invalid_interps,
                        reference_source="committed CandidateInterpretations in this Case",
                    ),
                )
            )
            continue

        if invalid_knowledge := tuple(sorted(set(item.knowledge_refs) - knowledge_ids)):
            rejected.append(
                AdmissionIssue(
                    "INVALID_KNOWLEDGE_REFERENCE",
                    "Knowledge references must be loaded in the current Case session.",
                    index,
                    reference_issue=VerificationReferenceIssue(
                        field=f"action.assessments[{index}].knowledge_refs",
                        code="INVALID_KNOWLEDGE_REFERENCE",
                        invalid_refs=invalid_knowledge,
                        reference_source="loaded KnowledgeSlices in context",
                    ),
                )
            )
            continue

        if item.finding_refs and finding_check is not None and not finding_check(item):
            rejected.append(AdmissionIssue(
                "FINDING_PREMISE_MISMATCH",
                "Cite current Findings and keep any explicit formal assertion binding exact.",
                index,
            ))
            continue

        if item.rival_disposition == "REFUTED" and item.assessment != "REFUTED":
            rejected.append(AdmissionIssue(
                "RIVAL_DISPOSITION_MISMATCH", "A refuted rival needs a REFUTED local judgment.",
                index,
            ))
            continue
        if item.absence_domain is not None and not any(
            observed_absence_domain(case_evidence[ref]) == item.absence_domain
            for ref in item.evidence_refs
        ):
            rejected.append(AdmissionIssue(
                "ASSESSMENT_ABSENCE_NOT_COVERED",
                "Cite material for the declared absence domain.", index,
            ))
            continue
        window_refs = item.basis_refs
        if item.basis_refs:
            invalid_window = item.basis_refs[0]
            try:
                if assessment_window is None:
                    raise ContractViolation("ASSESSMENT_WINDOW_NOT_DELIVERED")
                mapped_windows = []
                for invalid_window in item.basis_refs:
                    mapped_windows.append(assessment_window(invalid_window))
                windows = tuple(mapped_windows)
            except (BudgetExceeded, ContractViolation, PermissionDenied, UnsupportedCapability) as exc:
                code = str(exc).partition(":")[0]
                rejected.append(AdmissionIssue(
                    code, str(exc), index,
                    reference_issue=VerificationReferenceIssue(
                        field=f"action.assessments[{index}].basis_refs", code=code,
                        invalid_refs=(invalid_window,),
                        reference_source="Use exact receipt_id values from delivered_windows.",
                    ),
                ))
                continue
            item = item.model_copy(update={
                "span_refs": tuple(dict.fromkeys((*item.span_refs, *windows))),
                "basis_refs": (),
            })
        else:
            windows = ()
        # Relations may only point to sources already cited and validated above, or to
        # an admitted dependency. Normalize receipt and batch aliases before persistence.
        relation_aliases = {
            **batch_premises,
            **dict(zip(window_refs, windows, strict=False)),
        }
        relation_sources = {
            *windows, *item.span_refs, *item.evidence_refs, *item.finding_refs,
            *item.interpretation_refs, *item.knowledge_refs, *item.requires_premise_refs,
        }
        normalized_relations = tuple(
            relation.model_copy(update={
                "source_ref": relation_aliases.get(relation.source_ref, relation.source_ref),
            }) for relation in item.basis_relations
        )
        invalid_relations = tuple(sorted({
            relation.source_ref for relation in normalized_relations
            if relation.source_ref not in relation_sources
        }))
        if invalid_relations:
            rejected.append(AdmissionIssue(
                "INVALID_ASSESSMENT_RELATION_SOURCE",
                "Each relation must reference a cited, validated source or admitted dependency.",
                index,
                reference_issue=VerificationReferenceIssue(
                    field=f"action.assessments[{index}].basis_relations",
                    code="INVALID_ASSESSMENT_RELATION_SOURCE",
                    invalid_refs=invalid_relations,
                    reference_source="validated assessment sources and premise dependencies",
                ),
            ))
            continue
        item = item.model_copy(update={"basis_relations": normalized_relations})
        if item.causal_link is not None:
            link = item.causal_link
            relations = tuple(relation.model_copy(update={
                "source_ref": relation_aliases.get(relation.source_ref, relation.source_ref),
            }) for relation in link.basis_relations)
            if any(relation.source_ref not in relation_sources for relation in relations):
                rejected.append(AdmissionIssue(
                    "INVALID_CAUSAL_BASIS_SOURCE",
                    "Causal basis must reference cited, validated assessment sources.", index,
                ))
                continue
            field_sources = {
                *item.evidence_refs, *item.finding_refs,
                *(ref for ref in item.span_refs if span_basis is not None and span_basis(ref)),
                *(ref for ref in item.interpretation_refs if ref in grounded_interps),
            }
            if item.assessment != "SUPPORTED" or not any(
                relation.relation == "SUPPORTS" and relation.source_ref in field_sources
                for relation in relations
            ):
                rejected.append(AdmissionIssue(
                    "CAUSAL_SUPPORT_REQUIRED", "A supported causal link requires explicit supporting field evidence.", index,
                ))
                continue
            item = item.model_copy(update={"causal_link": link.model_copy(update={"basis_relations": relations})})
        if (
            len(item.span_refs) > 8 or len(item.finding_refs) > 8
            or len(item.evidence_refs) > 12 or len(item.interpretation_refs) > 8
        ):
            rejected.append(AdmissionIssue(
                "ASSESSMENT_BASIS_LIMIT",
                "Cite only the material needed for this judgment.",
                index,
            ))
            continue
        if item.assessment != "UNDETERMINED" or item.rival_disposition == "WEAKENED":
            direct_spans = bool(windows) or (bool(item.span_refs) if span_basis is None else any(
                span_basis(ref) for ref in item.span_refs
            ))
            has_field_basis = bool(
                direct_spans
                or item.evidence_refs
                or item.finding_refs
                or any(ref in grounded_interps for ref in item.interpretation_refs)
            )
            if not has_field_basis:
                code = (
                    "SKILL_ONLY_ASSESSMENT_REJECTED"
                    if item.knowledge_refs
                    else "ASSESSMENT_REQUIRES_FIELD_EVIDENCE"
                )
                rejected.append(
                    AdmissionIssue(
                        code,
                        "A directional assessment requires field evidence "
                        "(span_refs, evidence_refs, finding_refs, or grounded "
                        "interpretation_refs); "
                        "domain knowledge alone cannot support a field judgment.",
                        index,
                        reference_issue=VerificationReferenceIssue(
                            field=f"action.assessments[{index}]",
                            code=code,
                            invalid_refs=item.knowledge_refs,
                            reference_source=(
                                "field evidence (span_refs, evidence_refs, finding_refs)"
                            ),
                        ),
                    )
                )
                continue

        assessment_id = stable_assessment_id(
            case.case_id, goal.goal_id, assignment.assignment_ref, item,
            direct_goal_answer=direct,
        )
        if prior is not None and prior.proposal == item and prior.direct_goal_answer == direct:
            accepted.append((index, prior))
            batch_premises[f"assessments[{index}]"] = premise_id
            continue
        if assessment_id in known_assessments:
            # Revisiting an older proposal is a new revision, not a replay of history.
            assessment_id = "assess:" + sha256(
                f"{assessment_id}:{prior.assessment_id if prior else revision}".encode()
            ).hexdigest()
        revision += 1
        record = AssessmentRecord(
            assessment_id=assessment_id,
            case_id=case.case_id,
            goal_id=goal.goal_id,
            assignment_ref=assignment.assignment_ref,
            producer_ref=assignment.assignment_ref,
            authority="agent",
            case_revision=diagnosis_revision,
            scope_revision=active_scope.revision,
            proposal=item,
            checker_id=None,
            admitted_at=now,
            premise_id=premise_id,
            plan_revision=revision,
            previous_assessment_ref=prior.assessment_id if prior else None,
            direct_goal_answer=direct,
            grounding_span_refs=tuple(sorted({
                *item.span_refs,
                *(span for ref in item.interpretation_refs
                  for span in interpretation_spans.get(ref, ())),
            })),
            interpretation_basis_digests={
                ref: interpretation_basis_digests[ref] for ref in item.interpretation_refs
                if ref in interpretation_basis_digests
            },
        )
        known_assessments[assessment_id] = previous[premise_id] = record
        accepted.append((index, record))
        batch_premises[f"assessments[{index}]"] = premise_id

    return tuple(accepted), tuple(rejected)


def _error_reason(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        return ". ".join(
            f"{'.'.join(map(str, item['loc'])) or 'input'}: {item['msg']}" for item in exc.errors()
        )
    return str(exc)


def _check_assignment(
    assignment_ref: str,
    assignment: VerificationAssignment | None,
    revoked: Collection[str],
    case: CaseRecord,
    active_scope: InvestigationScope,
    diagnosis_revision: int,
    now: datetime,
) -> AdmissionIssue | None:
    if assignment_ref in revoked:
        return AdmissionIssue("ASSIGNMENT_REVOKED", "The Host revoked the assignment.")
    if assignment is None or assignment.assignment_ref != assignment_ref:
        return AdmissionIssue("ASSIGNMENT_NOT_FOUND", "No authoritative assignment exists.")
    if case.case_id != assignment.goal.case_id or active_scope.case_id != case.case_id:
        return AdmissionIssue(
            "CASE_MISMATCH", "The assignment or active scope belongs to another Case."
        )
    if case.status not in {CaseStatus.CREATED, CaseStatus.RUNNING}:
        return AdmissionIssue("CASE_INACTIVE", "The current Case is closed.")
    if assignment.granted_scope.revision != active_scope.revision:
        return AdmissionIssue("STALE_ASSIGNMENT_SCOPE", "The active investigation scope changed.")
    if (
        assignment.granted_scope.task_contract_revision != case.task.revision
        or active_scope.task_contract_revision != case.task.revision
    ):
        return AdmissionIssue("STALE_TASK_CONTRACT", "The task contract changed.")
    if assignment.goal.diagnosis_revision != diagnosis_revision:
        return AdmissionIssue("STALE_DIAGNOSIS_REVISION", "Ask the Host for a current assignment.")
    deadline = min(
        assignment.expires_at,
        assignment.budget.deadline_at,
        assignment.issued_at + timedelta(seconds=assignment.budget.wall_time_seconds),
    )
    if not assignment.issued_at <= now < deadline:
        return AdmissionIssue(
            "ASSIGNMENT_INACTIVE", "The assignment is outside its validity window."
        )
    return None


def _normalize_claim(
    claim: AtomicClaim, subject: ObjectIdentity, args: dict[str, object]
) -> AtomicClaim:
    # 跳过 `None`：身份里可有可无的选择子（如 `loc_rib` 的 `peer`）在 JSON 里是
    # null，`str(None)` 会写出字面量 `"None"`，既污染 Claim 身份，也会让下一次
    # 身份校验把它当成一个非法 IP。缺键比占位值更诚实。
    identity = {
        key: str(value)
        for key, value in subject.model_dump(mode="json").items()
        if value is not None
    }
    scope = ObjectSchemaRegistry.normalized_scope(subject, claim.scope)
    return AtomicClaim.model_validate(
        {
            "predicate": claim.predicate,
            "subject": {"object_type": claim.subject.object_type, "identity": identity},
            "args": args,
            "scope": scope,
            "polarity": claim.polarity,
        }
    )


def _investigation_target(claim: AtomicClaim) -> InvestigationTarget | None:
    r"""把一条已规范化的 Claim 投影成精确调查目标。

    字段名不是照抄身份键：`INTERFACE` 的 `name` 要改名为 `interface`，改名规则
    由 `verification/objects.py::investigation_selectors()` 按 `ObjectType` 给出。
    早期实现用「目标字段是否包含身份键」做包含判断，导致 `INTERFACE` / `VRRP_INSTANCE`
    / `ROUTE_MAP_ENTRY` 这类对象的完整身份无法表达，只能返回 `None`，最终被误判成
    `OUT_OF_GRANTED_SCOPE`。

    返回 `None` 表示“这条 Claim 没有可表达的目标”，调用方据此拒绝；不要在这里
    猜缺失的身份键（那不叫映射，叫伪造授权依据）。

    Args:
        claim: 已通过 `ObjectSchemaRegistry` 规范化的原子断言。

    Returns:
        精确目标；对象类型未登记投影规则或目标构造失败时返回 `None`。
    """
    selectors = investigation_selectors(claim.subject.object_type, claim.subject.identity)
    if selectors is None:
        return None
    parts = claim.scope.model_dump() | selectors
    if claim.subject.object_type is ObjectType.VRRP_INSTANCE:
        if parts["afi_safi"] not in (None, parts["family"]):
            return None
        parts["afi_safi"] = None  # family is the exact VRRP selector.
    if claim.predicate is PredicateName.RELATION_EXISTS:
        try:
            endpoint = RelationExistsArgs.model_validate(claim.args).policy
            policy = ObjectSchemaRegistry().validate_object(endpoint)
        except (ValidationError, ContractViolation):
            return None
        if (
            claim.subject.object_type is not ObjectType.BGP_PEER
            or not isinstance(policy, RoutingPolicyIdentity)
            or any(getattr(policy, field) != parts.get(field)
                   for field in ("device", "vrf", "afi_safi"))
        ):
            return None
        parts.update(stage=policy.stage, policy_name=policy.policy_name)
    if "input_prefix" in claim.args:
        prefix = claim.args["input_prefix"]
        if "prefix" in parts and parts["prefix"] != prefix:
            return None
        parts["prefix"] = prefix
    try:
        return InvestigationTarget.model_validate(parts)
    except ValidationError:
        return None


def _semantic_preflight(
    spec: PredicateSpec,
    subject: ObjectIdentity,
    evaluation: EvaluationContext,
    profiles: SemanticsProfileRegistry | None,
    evidence: tuple[EvidenceRecord, ...],
    *,
    case_id: str,
    parsers: frozenset[str],
) -> ProfileResolution:
    if profiles is None or not isinstance(subject, RoutingPolicyIdentity):
        return ProfileResolution(
            None, "SEMANTIC_PROFILE_UNAVAILABLE", "No profile source for this subject."
        )
    return resolve_policy_profile(
        profiles, spec, subject, evaluation, evidence, case_id=case_id, parsers=parsers
    )


def _option_issue(
    option: EvidenceQueryOption,
    target: InvestigationTarget,
    case: CaseRecord,
    assignment: VerificationAssignment,
    permissions: ReadPermissionPolicy,
    resolver: EvidenceRequirementResolver,
) -> AdmissionIssue | None:
    query_target = _option_target(option)
    if query_target is None or not query_target.matches_exactly(target):
        return AdmissionIssue(
            "UNRELATED_EVIDENCE_REQUEST", "The query does not serve the admitted target."
        )
    try:
        capability = resolver.capabilities.get(option.operation)
        if option.operation not in assignment.allowed_operations:
            raise PermissionDenied(f"Operation is outside the assignment: {option.operation}")
        request = ReadRequest(
            request_id="admission-preview",
            case_id=case.case_id,
            device=option.device,
            operation=option.operation,
            scope=option.scope,
            args=option.args,
        )
        permissions.check(case.task, request)
        capability.validate_request(request)
    except PermissionDenied as exc:
        return AdmissionIssue("READ_NOT_AUTHORIZED", str(exc))
    except UnsupportedCapability as exc:
        return AdmissionIssue("CAPABILITY_UNAVAILABLE", str(exc))
    except (ContractViolation, ValidationError) as exc:
        return AdmissionIssue("INVALID_REQUEST", _error_reason(exc))
    return None


def _binding_peer(target: InvestigationTarget) -> BgpPeerIdentity | None:
    if (
        not target.peer or not target.vrf or target.afi_safi != "ipv4"
        or target.stage not in {"bgp_import", "bgp_export"}
        or set(target.model_dump(exclude_none=True))
        - {"device", "vrf", "afi_safi", "peer", "stage", "prefix", "policy_name"}
    ):
        return None
    try:
        return BgpPeerIdentity(
            device=target.device, vrf=target.vrf, afi_safi=target.afi_safi,
            peer=ip_address(target.peer),
        )
    except (ValidationError, ValueError):
        return None


def policy_binding_discovery(
    assignment: VerificationAssignment,
) -> dict[str, EvidenceQueryOption]:
    """Anchor BGP configuration discovery to a delegated peer and direction."""
    if READ_DEVICE_CONFIG not in assignment.allowed_operations:
        return {}
    return {
        f"policy-binding:{index}": EvidenceQueryOption(
            operation=READ_DEVICE_CONFIG, device=target.device,
            scope=ReadScope(vrf=target.vrf, afi_safi=target.afi_safi),
            args={"section": "bgp"}, claim_target=target,
            need_ids=["bgp_peer.explicit_policy_binding"],
        )
        for index, target in enumerate(assignment.granted_scope.targets)
        if _binding_peer(target) is not None
    }


def claim_target_issue(
    claim: AtomicClaim,
    target: InvestigationTarget | None,
    case: CaseRecord,
    assignment: VerificationAssignment,
    active_scope: InvestigationScope,
    evaluation: EvaluationContext,
    evidence: Iterable[EvidenceRecord],
    parsers: frozenset[str],
) -> AdmissionIssue | None:
    """Check exact Claim targets or a policy dependency proved by a binding witness."""
    if target is None:
        return AdmissionIssue("INVALID_CLAIM", "Claim has no valid investigation target.")
    if not case.task.can_read(target.device):
        return AdmissionIssue("READ_NOT_AUTHORIZED", "Device is not readable.")
    input_bound_policy = (
        assignment.goal.route_input_evidence_ref is not None
        and claim.predicate is PredicateName.POLICY_EVALUATES_TO
    )
    if input_bound_policy:
        evidence = tuple(evidence)
        if not any(
            row.evidence_id == assignment.goal.route_input_evidence_ref
            and row.case_id == case.case_id
            and row.version.config_epoch == evaluation.config_epoch
            and row.version.state_epoch == evaluation.state_epoch
            for row in evidence
        ):
            return AdmissionIssue(
                "ROUTE_INPUT_EVIDENCE_UNAVAILABLE",
                "The actual route input is no longer applicable to the policy evaluation.",
            )
    if (
        not input_bound_policy and active_scope.admits(target)
        and assignment.granted_scope.contains_exact_target(target)
    ):
        return None
    if READ_DEVICE_CONFIG in assignment.allowed_operations and claim.predicate in {
        PredicateName.RELATION_EXISTS, PredicateName.POLICY_EVALUATES_TO,
    }:
        missing_binding = False
        for anchor in assignment.granted_scope.targets:
            peer = _binding_peer(anchor)
            if peer is None or not active_scope.admits(anchor):
                continue
            if anchor.policy_name not in (None, target.policy_name):
                continue
            if claim.predicate is PredicateName.RELATION_EXISTS:
                projected = anchor.model_copy(update={"prefix": None})
            else:
                if anchor.prefix is None:
                    continue
                projected = anchor.model_copy(update={"peer": None})
            projected = projected.model_copy(update={"policy_name": target.policy_name})
            if not projected.matches_exactly(target):
                continue
            if anchor.policy_name is not None and claim.predicate is PredicateName.RELATION_EXISTS:
                return None
            for record in evidence:
                if record.subject_key != peer.domain:
                    continue
                binding = policy_binding_relation(record)
                if binding is None or (
                    binding.source_object.identity["stage"],
                    binding.source_object.identity["policy_name"],
                ) != (target.stage, target.policy_name):
                    continue
                args = RelationExistsArgs(
                    relation_type="ROUTE_MAP_BOUND_TO_PEER", policy=binding.source_object
                )
                if binding_support(
                    record, peer, args, evaluation, case_id=case.case_id, parser_versions=parsers,
                )[0] is True:
                    return None
            missing_binding = True
        if missing_binding:
            return AdmissionIssue(
                "DEPENDENCY_UNRESOLVED", "An applicable peer policy binding must be observed first."
            )
    return AdmissionIssue(
        "OUT_OF_GRANTED_SCOPE", "Claim is outside the delegated verification target."
    )


#: 只读查询参数中允许出现的选择器名。
#:
#: 必须与 `InvestigationTarget` 的目标维度保持同步：授权检验、能力参数与 Claim
#: Scope 三者只有在使用同一套规范化字段时，精确比对才是可信的。漏一个字段的
#: 后果不是“更严格”，而是一条合法查询永远匹配不上（误判为 `READ_NOT_AUTHORIZED`）。
#:
#: `semantics` 是刻意排除在外的：它是**查询语义**（怎么读），不是**目标维度**
#: （读什么）。它参与请求/去重键（`read_option_key`），但不投影进
#: `InvestigationTarget`，也不与 Claim 目标比对。
_OPTION_SELECTORS = frozenset(
    {
        "vrf",
        "afi_safi",
        "stage",
        "table",
        "peer",
        "prefix",
        "policy_name",
        "interface",
        "vrid",
        "family",
        "sequence",
    }
)


def _option_target(option: EvidenceQueryOption) -> InvestigationTarget | None:
    r"""把一个只读查询候选投影成精确目标，用于与 Claim 目标做精确比对。

    允许的选择器必须与 `InvestigationTarget` 的字段集合保持一致：否则一条合法
    查询会因为“它的参数不在这张白名单里”而永远匹配不上，最终表现为
    `READ_NOT_AUTHORIZED`，看起来像越权，实际是白名单漏了字段。

    这里只校验“参数名在允许集合内、值是标量”，取值约束交给
    `InvestigationTarget` 的模型校验（`vrid` 区间、`sequence` 正数），
    避免在两处各写一套规则。

    Args:
        option: 需求解析产出的查询候选。

    Returns:
        精确目标；含未知参数或非标量取值时返回 `None`。
    """
    if option.operation == READ_DEVICE_CONFIG:
        target = option.claim_target
        if (
            target is None
            or (target.policy_name is None and _binding_peer(target) is None)
            or target.stage is None
            or target.device != option.device
            or option.scope != ReadScope(vrf=target.vrf, afi_safi=target.afi_safi)
            or option.args != {"section": "bgp"}
        ):
            return None
        return target
    if option.operation == READ_VRRP_STATUS:
        target = option.claim_target
        if target is None or option.scope != ReadScope() or option.args:
            return None
        if (
            target.device != option.device or target.interface is None
            or target.vrid is None or target.family not in {"ipv4", "ipv6"}
            or set(target.model_dump(exclude_none=True))
            != {"device", "interface", "vrid", "family"}
        ):
            return None
        return target
    if option.claim_target is not None:
        return None
    return _read_target(option.device, option.scope, option.args)


def _read_target(
    device: str, scope: ReadScope, args: Mapping[str, object],
) -> InvestigationTarget | None:
    # `semantics` 是查询语义（怎么读），不参与目标身份比对，先摘出去。
    selectors = {key: value for key, value in args.items() if key != "semantics"}
    if not _OPTION_SELECTORS.issuperset(selectors):
        return None
    # 只接受标量；bool 是 int 的子类，必须单独排除，否则 True 会被当成 1。
    if any(
        isinstance(value, bool) or not isinstance(value, str | int)
        for value in selectors.values()
    ):
        return None
    try:
        return InvestigationTarget.model_validate(
            scope.model_dump() | {"device": device} | selectors
        )
    except ValidationError:
        return None


# Selectors defined by the read capabilities. Semantic subjects such as a
# policy name may coexist on a Goal target without being a query selector.
_NETWORK_READ_SELECTORS = {
    READ_BGP_PEER: ("vrf", "afi_safi", "peer"),
    READ_BGP_ROUTE: ("vrf", "afi_safi", "table", "peer", "prefix"),
    READ_IP_ROUTE: ("vrf", "afi_safi", "table", "prefix"),
}


def observation_grant_target(operation: str, target: InvestigationTarget) -> InvestigationTarget:
    fields = _NETWORK_READ_SELECTORS.get(operation)
    if fields is None:
        return target
    selectors = {name: getattr(target, name) for name in fields}
    if operation == READ_BGP_ROUTE and target.stage is not None:
        stage_tables = {
            "bgp_import": {"adj_rib_in_pre_policy", "adj_rib_in_post_policy"},
            "bgp_export": {"adj_rib_out"},
        }
        if target.table not in stage_tables.get(target.stage, ()):
            # A stage without a matching read view does not authorize one implicitly.
            selectors["stage"] = target.stage
    return InvestigationTarget(device=target.device, **selectors)


def observation_target(request: ReadRequest) -> InvestigationTarget | None:
    """Map the actual query scope without borrowing selectors from a premise."""
    if request.operation in {READ_CLI, READ_DEVICE_CONFIG, READ_VRRP_STATUS}:
        if request.operation == READ_VRRP_STATUS and request.args:
            return None
        return InvestigationTarget(device=request.device) if request.scope == ReadScope() else None
    prefix_semantics = request.args.get("semantics", PrefixQuerySemantics.EXACT_PREFIX)
    if (
        not isinstance(prefix_semantics, str)
        or prefix_semantics.casefold() != PrefixQuerySemantics.EXACT_PREFIX
    ):
        return None
    return _read_target(request.device, request.scope, request.args)


def read_option_key(request: ReadRequest | EvidenceQueryOption) -> str:
    # A BGP config read fetches a device section regardless of the serving Claim's selectors.
    scope = None if request.operation == READ_DEVICE_CONFIG else request.scope.model_dump()
    return json.dumps([request.operation, request.device, scope, request.args or {}],
                      sort_keys=True, separators=(",", ":"))


def _budget_covers(
    assignment: VerificationAssignment,
    ledger: BudgetLedger,
    resources: tuple[BudgetResource, ...],
    accepted: list[AdmittedClaim],
    options: list[EvidenceQueryOption],
    lease_usage: Mapping[BudgetResource, int] | None,
) -> bool:
    reserved = ledger.reservations.get(assignment.budget.lease_ref, {})
    quotas = {quota.resource: quota.limit for quota in assignment.budget.quotas}
    # Project the minimum demand within this response. The lease is unchanged.
    read_groups = {
        frozenset(read_option_key(option) for option in group)
        for group in [*(item.evidence_plan.query_options for item in accepted), options]
        if group
    }
    projected = {
        BudgetResource.VERIFY_STEP: len(accepted) + 1,
        BudgetResource.NETWORK_READ: len(read_groups),
    }
    usage = lease_usage or {}
    return all(
        min(reserved.get(resource, 0), quotas.get(resource, 0))
        >= projected[resource] + usage.get(resource, 0)
        for resource in resources
    )
