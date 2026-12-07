"""VerificationGoal is intent; Host-issued VerificationAssignment is execution authority.

Contracts are frozen Pydantic records; enforcement still belongs to the trusted Host,
Case budget ledger, and Gateway. A deserialized assignment is never proof of authority.
"""

from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import AwareDatetime, Field, StringConstraints, model_validator
from pydantic_core import PydanticCustomError

from anthill.contracts.base import StrictModel
from anthill.contracts.claims import AtomicClaim, ObjectRef
from anthill.contracts.cognition import EvidenceAssessment as EvidenceAssessment
from anthill.contracts.cognition import SubmitClaims
from anthill.contracts.diagnosis import CliReadProposal, DiagnosisReadProposal, SkillLoadProposal
from anthill.contracts.enums import BudgetResource
from anthill.contracts.evidence import Coverage, EvaluationContext
from anthill.contracts.evidence_access import EvidenceAction, EvidenceQuote
from anthill.contracts.scopes import InvestigationScope, InvestigationTarget

Ref = Annotated[str, StringConstraints(min_length=1)]
CausalScope = Literal[
    "POSSIBLE_CAUSE", "ACTUAL_FAULT_CONTRIBUTION", "PRIMARY_CAUSE", "SOLE_CAUSE",
    "REPAIR_SUFFICIENCY",
]
VerificationScope = Literal["PREMISE_ONLY", "FULL_MECHANISM"]
CliCaptureAccess = Literal["ARCHIVE", "ACQUIRE_AND_ARCHIVE"]


class VerificationPurpose(StrEnum):
    CONFIRM_MECHANISM = "CONFIRM_MECHANISM"
    FALSIFY_MECHANISM = "FALSIFY_MECHANISM"
    DISTINGUISH_HYPOTHESES = "DISTINGUISH_HYPOTHESES"
    RESOLVE_CAUSAL_LINK = "RESOLVE_CAUSAL_LINK"
    DISCOVER_DEPENDENCY = "DISCOVER_DEPENDENCY"
    RESOLVE_CONTRADICTION = "RESOLVE_CONTRADICTION"


def _validate_goal_fields(
    *,
    purpose: VerificationPurpose,
    hypothesis_refs: tuple[str, ...],
    critical_unknown_refs: tuple[str, ...],
    object_refs: tuple[str, ...],
    evidence_refs: tuple[str, ...],
    span_refs: tuple[str, ...],
    finding_refs: tuple[str, ...],
    parent_goal_ref: str | None,
    goal_id: str | None = None,
) -> None:
    for name, refs in (
        ("hypothesis_refs", hypothesis_refs),
        ("critical_unknown_refs", critical_unknown_refs),
        ("object_refs", object_refs),
        ("evidence_refs", evidence_refs),
        ("span_refs", span_refs),
        ("finding_refs", finding_refs),
    ):
        if len(set(refs)) != len(refs):
            raise PydanticCustomError(
                "diagnosis_duplicate_goal_ref", "Use unique refs in this field.",
                {"field": name},
            )
    if goal_id is not None and parent_goal_ref == goal_id:
        raise PydanticCustomError(
            "diagnosis_self_parent_goal", "A goal must not reference itself as its parent.",
            {"field": "parent_goal_ref"},
        )
    if (
        purpose
        in {
            VerificationPurpose.CONFIRM_MECHANISM,
            VerificationPurpose.FALSIFY_MECHANISM,
        }
        and not hypothesis_refs
    ):
        raise PydanticCustomError(
            "diagnosis_missing_goal_hypothesis",
            "Confirming or falsifying needs a hypothesis ref.",
            {"field": "hypothesis_refs"},
        )
    if (
        purpose is VerificationPurpose.DISTINGUISH_HYPOTHESES
        and len(hypothesis_refs) < 2
    ):
        raise PydanticCustomError(
            "diagnosis_distinguish_hypotheses",
            "Include at least two distinct hypothesis refs.",
            {"field": "hypothesis_refs"},
        )


class _AssessmentGoal(StrictModel):
    assessment_scope: Ref | None = None
    causal_scope: CausalScope | None = None
    verification_scope: VerificationScope = "PREMISE_ONLY"

class VerificationCliRead(StrictModel):
    """Request one exact read-only command for a verification objective."""

    device: Ref = Field(max_length=120)
    command: Ref = Field(max_length=240)


class VerificationGoalProposal(_AssessmentGoal):
    """Verification intent and selected targets. The Host binds IDs and authority."""

    requested_operation: Ref | None = Field(default=None, max_length=80)
    cli_reads: tuple[VerificationCliRead, ...] = Field(default=(), max_length=4)
    targets: tuple[InvestigationTarget, ...] = Field(default=(), max_length=4)
    question: str = Field(min_length=1)
    purpose: VerificationPurpose = VerificationPurpose.CONFIRM_MECHANISM
    hypothesis_refs: tuple[Ref, ...] = ()
    critical_unknown_refs: tuple[Ref, ...] = ()
    object_refs: tuple[Ref, ...] = ()
    span_refs: tuple[Ref, ...] = Field(default=(), max_length=8)
    evidence_refs: tuple[Ref, ...] = ()
    evidence_handoff_requested: bool = False
    finding_refs: tuple[Ref, ...] = ()
    expected_decision_impact: str = Field(
        default="Determine whether the targeted hypothesis mechanism holds.",
        min_length=1,
    )
    parent_goal_ref: Ref | None = None
    # A missing route source retains the legacy modeled (what-if) evaluation.
    route_input_evidence_ref: Ref | None = None

    @model_validator(mode="after")
    def validate_purpose_and_refs(self) -> "VerificationGoalProposal":
        _validate_goal_fields(
            purpose=self.purpose,
            hypothesis_refs=self.hypothesis_refs,
            critical_unknown_refs=self.critical_unknown_refs,
            object_refs=self.object_refs,
            evidence_refs=self.evidence_refs,
            span_refs=self.span_refs,
            finding_refs=self.finding_refs,
            parent_goal_ref=self.parent_goal_ref,
        )
        return self

    def bind(
        self,
        *,
        goal_id: str,
        case_id: str,
        diagnosis_revision: int,
        requested_scope_ref: str,
        evaluation_context_ref: str,
    ) -> "VerificationGoal":
        """Bind Host-owned identity, case, scope, and revision into a full VerificationGoal."""
        return VerificationGoal(
            goal_id=goal_id,
            case_id=case_id,
            diagnosis_revision=diagnosis_revision,
            question=self.question,
            purpose=self.purpose,
            requested_scope_ref=requested_scope_ref,
            evaluation_context_ref=evaluation_context_ref,
            hypothesis_refs=self.hypothesis_refs,
            critical_unknown_refs=self.critical_unknown_refs,
            object_refs=self.object_refs,
            span_refs=self.span_refs,
            evidence_refs=self.evidence_refs,
            finding_refs=self.finding_refs,
            expected_decision_impact=self.expected_decision_impact,
            parent_goal_ref=self.parent_goal_ref,
            route_input_evidence_ref=self.route_input_evidence_ref,
            assessment_scope=self.assessment_scope,
            causal_scope=self.causal_scope,
            verification_scope=self.verification_scope,
        )


class VerificationGoal(_AssessmentGoal):
    """Agent-proposed verification QUESTION, never a permission grant."""

    goal_id: Ref
    case_id: Ref
    diagnosis_revision: int = Field(strict=True, ge=0)
    question: str = Field(min_length=1)
    purpose: VerificationPurpose

    # Proposed references resolved by the Host. A reference is NOT authority.
    requested_scope_ref: Ref
    evaluation_context_ref: Ref
    hypothesis_refs: tuple[Ref, ...] = ()
    critical_unknown_refs: tuple[Ref, ...] = ()
    object_refs: tuple[Ref, ...] = ()
    span_refs: tuple[Ref, ...] = Field(default=(), max_length=8)
    evidence_refs: tuple[Ref, ...] = ()
    finding_refs: tuple[Ref, ...] = ()
    expected_decision_impact: str = Field(min_length=1)
    parent_goal_ref: Ref | None = None
    # A missing route source retains the legacy modeled (what-if) evaluation.
    route_input_evidence_ref: Ref | None = None
    mechanism_subject: Ref | None = None
    mechanism_revision: int | None = Field(default=None, ge=0)
    mechanism_statement: Ref | None = None

    @property
    def subject_ref(self) -> str:
        return self.mechanism_subject or self.goal_id

    @property
    def proposition(self) -> str:
        return self.mechanism_statement or self.question

    @property
    def plan_addressable_refs(self) -> frozenset[str]:
        """Diagnostic obligations a ClaimProposal can address."""
        return frozenset(self.hypothesis_refs + self.critical_unknown_refs)

    @model_validator(mode="after")
    def validate_purpose_and_refs(self) -> "VerificationGoal":
        _validate_goal_fields(
            purpose=self.purpose,
            hypothesis_refs=self.hypothesis_refs,
            critical_unknown_refs=self.critical_unknown_refs,
            object_refs=self.object_refs,
            evidence_refs=self.evidence_refs,
            span_refs=self.span_refs,
            finding_refs=self.finding_refs,
            parent_goal_ref=self.parent_goal_ref,
            goal_id=self.goal_id,
        )
        return self


class ResourceQuota(StrictModel):
    resource: BudgetResource
    limit: int = Field(strict=True, ge=0)


class LocalBudgetGrant(StrictModel):
    """Display of Host-reserved local quotas; BudgetLedger is authoritative."""

    lease_ref: Ref
    quotas: tuple[ResourceQuota, ...]
    wall_time_seconds: int = Field(strict=True, gt=0)
    deadline_at: AwareDatetime

    @model_validator(mode="after")
    def unique_resources(self) -> "LocalBudgetGrant":
        keys = [q.resource for q in self.quotas]
        if len(keys) != len(set(keys)):
            raise ValueError("budget resource must not appear twice")
        return self


class VerificationAssignment(StrictModel):
    """Host 签发的 VerificationGoal 执行委派。

    定义 Verifier 可以调查什么、使用什么能力、
    消耗多少资源，以及委派的有效期限。

    本对象本身不是权限凭证。
    执行时必须由 Host 校验权威授权状态。
    """

    assignment_ref: Ref

    # 验证目标
    goal: VerificationGoal

    # Host 批准的实际调查范围
    granted_scope: InvestigationScope

    # Host 批准的正式需求取证操作、独立观测操作及决定性 Claim 权限
    allowed_operations: frozenset[Ref]
    observation_operations: frozenset[Ref] = frozenset()
    # Whole device capture authority for the exact command, separate from goal selectors.
    cli_capture_commands: dict[Ref, dict[Ref, CliCaptureAccess]] = Field(default_factory=dict)
    normalized_config_devices: frozenset[Ref] = frozenset()
    allow_decisive_claims: bool = True

    # Host 授权记录
    authorization_ref: Ref

    # 本次委派的局部预算
    budget: LocalBudgetGrant

    # 委派有效期
    issued_at: AwareDatetime
    expires_at: AwareDatetime

    @model_validator(mode="after")
    def verify_local_consistency(self) -> "VerificationAssignment":

        if self.goal.case_id != self.granted_scope.case_id:
            raise ValueError("scope belongs to a different case")
        if not self.cli_capture_commands.keys() <= self.granted_scope.devices:
            raise ValueError("CLI capture devices must belong to the assignment")
        if self.cli_capture_commands and "READ_CLI" not in self.observation_operations:
            raise ValueError("CLI capture grants require READ_CLI observation authority")
        if not self.normalized_config_devices <= self.granted_scope.devices:
            raise ValueError("normalized config devices must belong to the assignment")


        if self.issued_at >= self.expires_at:
            raise ValueError("assignment expiration must follow issuance")

        if self.budget.deadline_at > self.expires_at:
            raise ValueError("budget deadline cannot exceed assignment expiration")

        if self.budget.deadline_at <= self.issued_at:
            raise ValueError("budget deadline must follow issuance")

        if not self.granted_scope.targets:
            raise ValueError("empty granted scope")

        return self


class GoalResolutionStatus(StrEnum):
    ANSWERED = "ANSWERED"
    PARTIALLY_ANSWERED = "PARTIALLY_ANSWERED"
    UNRESOLVED = "UNRESOLVED"
    BLOCKED = "BLOCKED"
    CONTRADICTORY = "CONTRADICTORY"


ProposalText = Annotated[str, StringConstraints(min_length=1, pattern=r"\S")]


ClaimRole = Literal["DECISIVE", "DEPENDENCY", "AUXILIARY"]


class ObligationStatus(StrEnum):
    OPEN = "OPEN"
    RUNNING = "RUNNING"
    DISCHARGED = "DISCHARGED"
    BLOCKED = "BLOCKED"
    INVALIDATED = "INVALIDATED"
    WAIVED = "WAIVED"


class ObligationTransition(StrictModel):
    previous: ObligationStatus | None
    status: ObligationStatus
    reason_code: Ref
    basis_ref: Ref | None = None
    recorded_at: AwareDatetime


class VerificationObligation(StrictModel):
    """Host-owned responsibility with an audit projection; findings stay in their store."""

    obligation_id: Ref
    goal_id: Ref
    assignment_ref: Ref
    claim_id: Ref
    role: ClaimRole
    evaluation: EvaluationContext
    requires_true: tuple[Ref, ...] = ()
    status: ObligationStatus = ObligationStatus.OPEN
    finding_ref: Ref | None = None
    reason_code: Ref
    transitions: tuple[ObligationTransition, ...]


PremiseRole = Literal[
    "FACTUAL",
    "STRUCTURAL",
    "MECHANISM_CONDITION",
    "MECHANISM_WITNESS",
    "RIVAL_EXPLANATION",
]
RivalRelation = Literal["DEFEATER", "ALTERNATIVE", "CO_CONTRIBUTOR"]
RivalDisposition = Literal[
    "REFUTED", "WEAKENED", "UNRESOLVED", "UNOBSERVABLE", "MAY_COEXIST", "SCOPE_NARROWED",
]


class ClaimProposal(StrictModel):
    """Agent's assessment of a claim's relevance to its assigned goal."""

    claim: AtomicClaim
    role: ClaimRole
    relevance: ProposalText
    addresses_refs: tuple[ProposalText, ...] = ()
    requires_true: tuple[ProposalText, ...] = ()


class AssessmentBasisRelation(StrictModel):
    """How a cited, validated source affects this specific assessment."""

    source_ref: ProposalText
    relation: Literal["SUPPORTS", "WEAKENS", "REFUTES", "NECESSARY_CONDITION"]
    explanation: ProposalText


class AssessmentHypothesisRelation(StrictModel):
    """Explicit effect of the assessed proposition on a named hypothesis."""

    hypothesis_ref: ProposalText
    relation: Literal["SUPPORTS", "WEAKENS", "REFUTES"]
    explanation: ProposalText


class CausalLinkProposal(StrictModel):
    """An explicit agent-proposed causal relation, not an admission of truth."""

    source_ref: ProposalText
    target_ref: ProposalText
    mechanism: ProposalText
    basis_relations: tuple[AssessmentBasisRelation, ...] = Field(min_length=1, max_length=24)

    @model_validator(mode="after")
    def distinct_endpoints(self) -> Self:
        if self.source_ref == self.target_ref:
            raise PydanticCustomError(
                "assessment_causal_link_endpoints",
                "Use the assigned hypothesis as source_ref and a distinct reported symptom as target_ref.",
                {"field": "target_ref"},
            )
        return self


class AssessmentPremise(StrictModel):
    """Agent-proposed local evidence assessment for an open or hybrid VerificationGoal.

    Never constitutes a deterministic Checker verdict, VerificationFinding, or overall
    Goal sufficiency result.
    """

    statement: ProposalText
    premise_role: PremiseRole = "FACTUAL"
    assessment: EvidenceAssessment
    conclusion_scope: ProposalText | None = None
    causal_scope: CausalScope | None = None
    rival_relation: RivalRelation | None = None
    rival_disposition: RivalDisposition | None = None
    requires_premise_refs: tuple[ProposalText, ...] = Field(default=(), max_length=12)
    finding_claim: AtomicClaim | None = None
    absence_domain: ProposalText | None = None
    basis_refs: tuple[ProposalText, ...] = Field(default=(), max_length=8)
    basis_relations: tuple[AssessmentBasisRelation, ...] = Field(default=(), max_length=24)
    span_refs: tuple[ProposalText, ...] = Field(default=(), max_length=8)
    evidence_refs: tuple[ProposalText, ...] = Field(default=(), max_length=12)
    finding_refs: tuple[ProposalText, ...] = Field(default=(), max_length=8)
    interpretation_refs: tuple[ProposalText, ...] = Field(default=(), max_length=8)
    knowledge_refs: tuple[ProposalText, ...] = Field(default=(), max_length=6)
    addresses_refs: tuple[ProposalText, ...] = Field(default=(), max_length=8)
    hypothesis_relations: tuple[AssessmentHypothesisRelation, ...] = Field(default=(), max_length=8)
    causal_link: CausalLinkProposal | None = None
    explanation: ProposalText
    limitations: tuple[ProposalText, ...] = Field(default=(), max_length=8)
    unresolved_conditions: tuple[ProposalText, ...] = Field(default=(), max_length=8)

    @model_validator(mode="after")
    def unique_refs(self) -> Self:
        if self.premise_role != "RIVAL_EXPLANATION" and (
            self.rival_relation is not None or self.rival_disposition is not None
        ):
            raise PydanticCustomError(
                "verification_assessment_rival_role",
                "Rival metadata requires a RIVAL_EXPLANATION premise", {"field": "role"},
            )
        for field, refs in (
            ("requires_premise_refs", self.requires_premise_refs),
            ("basis_refs", self.basis_refs),
            ("span_refs", self.span_refs),
            ("evidence_refs", self.evidence_refs),
            ("finding_refs", self.finding_refs),
            ("interpretation_refs", self.interpretation_refs),
            ("knowledge_refs", self.knowledge_refs),
            ("addresses_refs", self.addresses_refs),
        ):
            if len(set(refs)) != len(refs):
                raise PydanticCustomError(
                    "assessment_duplicate_ref",
                    "Use unique refs in this field.",
                    {"field": field},
                )
        return self


class DirectAssessment(StrictModel):
    """Assess the exact assigned proposition using delivered material."""

    assessment: EvidenceAssessment
    absence_domain: ProposalText | None = None
    basis_refs: tuple[ProposalText, ...] = Field(
        default=(), max_length=8,
        description="Cite delivered Evidence or Finding IDs, retained spans, or substantive archive receipt IDs (receipt:<id>@start:end for a confirmed subrange). Directional assessments require applicable basis.",
    )
    basis_relations: tuple[AssessmentBasisRelation, ...] = Field(default=(), max_length=24)
    requires_premise_refs: tuple[ProposalText, ...] = Field(default=(), max_length=12)
    hypothesis_relations: tuple[AssessmentHypothesisRelation, ...] = Field(default=(), max_length=8)
    causal_link: CausalLinkProposal | None = None
    explanation: ProposalText
    limitations: tuple[ProposalText, ...] = Field(default=(), max_length=8)
    unresolved_conditions: tuple[ProposalText, ...] = Field(default=(), max_length=8)


class PremiseConflict(StrictModel):
    invalidated_ref: ProposalText
    conflict_evidence_refs: tuple[ProposalText, ...] = Field(min_length=1, max_length=8)


class VerificationArgument(StrictModel):
    subject_ref: Ref
    coverage: VerificationScope
    subject_revision: int | None = None
    basis_refs: tuple[Ref, ...] = ()
    mechanism_revision: int | None = None
    observation_refs: tuple[Ref, ...] = ()
    premise_conflict: PremiseConflict | None = None
    conflict_revision: int | None = None
    reviewed_conflict_refs: tuple[Ref, ...] = ()
    causal_effect_ref: Ref | None = None


class AssessmentRecord(StrictModel):
    """Host-admitted local assessment record; authority remains 'agent'."""

    assessment_id: Ref
    case_id: Ref
    goal_id: Ref
    assignment_ref: Ref
    producer_ref: Ref
    authority: Literal["agent"] = "agent"
    case_revision: int = Field(strict=True, ge=0)
    scope_revision: int = Field(strict=True, ge=0)
    proposal: AssessmentPremise
    checker_id: None = None
    admitted_at: AwareDatetime
    premise_id: Ref | None = None
    plan_revision: int = Field(default=0, ge=0)
    previous_assessment_ref: Ref | None = None
    direct_goal_answer: bool = False
    grounding_span_refs: tuple[Ref, ...] = ()
    interpretation_basis_digests: dict[str, str] = Field(default_factory=dict)
    argument: VerificationArgument | None = None
    withdrawn: bool = False


class VerificationReferenceIssue(StrictModel):
    """Host feedback for a rejected reference, separate from claim truth."""

    field: Ref
    code: Ref
    invalid_refs: tuple[Ref, ...]
    retryable: bool = True
    reference_source: Ref


class ReadNetworkAction(StrictModel):
    kind: Literal["READ_NETWORK"]
    request: DiagnosisReadProposal


class ReadCliAction(StrictModel):
    kind: Literal["READ_CLI"]
    request: CliReadProposal


class InspectEvidenceAction(StrictModel):
    kind: Literal["INSPECT_EVIDENCE"]
    request: EvidenceAction


class LoadSkillAction(StrictModel):
    kind: Literal["LOAD_SKILL"]
    request: SkillLoadProposal


class EvaluateAction(StrictModel):
    kind: Literal["EVALUATE"]
    claims: list[ClaimProposal] = Field(default_factory=list)
    assessments: list[DirectAssessment | AssessmentPremise | VerificationReferenceIssue] = Field(
        default_factory=list, max_length=16,
    )

    @model_validator(mode="after")
    def require_work(self) -> Self:
        if not (self.claims or self.assessments):
            raise PydanticCustomError(
                "verification_evaluate_requires_work",
                "EVALUATE requires at least one claim or assessment",
            )
        return self


class DiscoverBindingAction(StrictModel):
    kind: Literal["DISCOVER_BINDING"]
    token: ProposalText


class RetryObligationAction(StrictModel):
    kind: Literal["RETRY_OBLIGATION"]
    obligation_refs: tuple[ProposalText, ...] = Field(min_length=1)


class ReportAction[Assessment](StrictModel):
    kind: Literal["STOP"]
    decision_impact: ProposalText | None = Field(
        default=None,
        description="Optional diagnostic implication or next investigation suggested by the accepted findings and assessments.",
    )
    reason: ProposalText | None = Field(
        default=None, description="Explain why the investigation is complete or what still limits it.",
    )
    assessments: list[Assessment] = Field(
        default_factory=list, max_length=16,
        description="New local or overall judgments. Previously admitted judgments are retained.",
    )
    unresolved_conditions: tuple[ProposalText, ...] = Field(default=(), max_length=8)
    limitations: tuple[ProposalText, ...] = Field(default=(), max_length=8)


class StopAction(ReportAction[DirectAssessment | AssessmentPremise | VerificationReferenceIssue]):
    report_issues: tuple[VerificationReferenceIssue, ...] = ()


LocalVerificationRef = Annotated[str, StringConstraints(pattern=r"^local:[A-Za-z0-9_-]{1,48}$")]
VerificationStatement = Annotated[str, StringConstraints(min_length=1, max_length=1200, pattern=r"\S")]
ConditionRole = Literal["NECESSARY", "SUPPORTING", "DISCRIMINATING", "COUNTEREXAMPLE"]


class VerificationCondition(StrictModel):
    ref: LocalVerificationRef
    statement: VerificationStatement
    role: ConditionRole
    target_objects: tuple[ProposalText, ...] = Field(default=(), max_length=8)
    supersedes: ProposalText | None = None


class VerificationClaim(StrictModel):
    ref: LocalVerificationRef
    statement: VerificationStatement
    basis_refs: tuple[ProposalText | EvidenceQuote, ...] = Field(min_length=1, max_length=8)
    target_objects: tuple[ProposalText, ...] = Field(default=(), max_length=8)
    supersedes: ProposalText | None = None


class VerificationLead(VerificationClaim):
    goal_critique: Literal["UNCLEAR_GOAL", "GOAL_PREMISE_INVALID"] | None = None


class VerificationConflict(StrictModel):
    invalidated_ref: ProposalText
    conflict_evidence_refs: tuple[ProposalText | EvidenceQuote, ...] = Field(
        min_length=1, max_length=8
    )


class VerificationJudgment(StrictModel):
    judgment: EvidenceAssessment
    rationale: VerificationStatement
    basis_refs: tuple[ProposalText | EvidenceQuote, ...] = Field(
        default=(), max_length=8,
        description="Cite delivered facts, substantive spans or exact quotes. "
                    "Field evidence is required except for UNDETERMINED.",
    )
    ref: LocalVerificationRef | None = Field(
        default=None, description="Optional local: alias for use in this response.",
    )
    subject: ProposalText | None = Field(
        default=None, description="Omit for the assigned goal. Otherwise cite a current Condition, "
                                  "Claim or delivered candidate interpretation.",
    )
    absence_domain: ProposalText | None = None
    premise_conflict: VerificationConflict | None = None
    reviewed_conflict_refs: tuple[ProposalText, ...] = Field(default=(), max_length=4)
    claims_causal_effect: bool = Field(
        default=False, strict=True, description="Only a SUPPORTED full mechanism of actual fault "
                                                "contribution to a reported symptom.",
    )
    target_symptom_indices: tuple[Annotated[int, Field(strict=True, ge=0)], ...] = Field(
        default=(), max_length=1, description="Select one reported symptom for claims_causal_effect.",
    )
    supersedes: ProposalText | None = None


class SubmitVerificationUpdate(StrictModel):
    kind: Literal["SUBMIT_VERIFICATION_UPDATE"]
    conditions: tuple[VerificationCondition, ...] = Field(default=(), max_length=12)
    claims: tuple[VerificationClaim, ...] = Field(default=(), max_length=12)
    assessments: tuple[VerificationJudgment, ...] = Field(default=(), max_length=16)
    leads: tuple[VerificationLead, ...] = Field(default=(), max_length=8)
    retract_refs: tuple[ProposalText, ...] = Field(default=(), max_length=16)

    @model_validator(mode="after")
    def has_changes(self) -> Self:
        if not (
            self.claims or self.conditions or self.assessments or self.leads or self.retract_refs
        ):
            raise ValueError("Supply at least one verification change.")
        return self


class VerificationCognitionRecord(StrictModel):
    ref: Ref
    assignment_ref: Ref
    kind: Literal["condition", "claim", "lead"]
    statement: VerificationStatement
    target_objects: tuple[Ref, ...] = ()
    basis_refs: tuple[Ref, ...] = ()
    field_basis_refs: tuple[Ref, ...] = ()
    observation_refs: tuple[Ref, ...] = ()
    role: ConditionRole | None = None
    goal_critique: Literal["UNCLEAR_GOAL", "GOAL_PREMISE_INVALID"] | None = None
    supersedes: Ref | None = None
    withdrawn: bool = False


class ReportVerification(StrictModel):
    kind: Literal["REPORT_VERIFICATION"]
    assessment_refs: tuple[ProposalText, ...] = Field(default=(), max_length=16)
    summary: VerificationStatement | None = None
    stop_intent: Literal["COMPLETE", "PARTIAL", "BLOCKED", "GOAL_PREMISE_INVALID"] = "COMPLETE"


class RequestVerificationRead(StrictModel):
    kind: Literal["REQUEST_VERIFICATION_READ"]
    read: VerificationCliRead
    reason: VerificationStatement


class GoalAnalysis(StrictModel):
    """Verifier's explicit interpretation of the unchanged assigned proposition."""

    assessment_scope: Ref | None = None
    causal_scope: CausalScope | None = None
    rationale: Ref


class ScopingProposal(StrictModel):
    objective: ProposalText = Field(max_length=600)
    known_objects: tuple[ObjectRef, ...] = Field(min_length=1, max_length=12)
    structural_unknowns: tuple[ProposalText, ...] = Field(min_length=1, max_length=8)
    boundary_devices: tuple[ProposalText, ...] = Field(min_length=1, max_length=12)
    expected_result: ProposalText | None = Field(default=None, max_length=600)


class RequestDiscoveryAction(ScopingProposal):
    kind: Literal["REQUEST_DISCOVERY"]


VerificationAction = Annotated[
    ReadNetworkAction | ReadCliAction | InspectEvidenceAction | LoadSkillAction
    | EvaluateAction | DiscoverBindingAction | RetryObligationAction | StopAction
    | RequestDiscoveryAction | SubmitVerificationUpdate | ReportVerification
    | RequestVerificationRead | SubmitClaims,
    Field(discriminator="kind"),
]


class VerificationTurnProposal(StrictModel):
    """Scripted verification input for the deterministic plan entry point."""

    action: VerificationAction
    goal_analysis: GoalAnalysis | None = Field(
        default=None,
        description="Optional interpretation. Supply scope fields only for distinctions not already fixed in the assignment.",
    )


class GoalAssessment(StrictModel):
    """Current Agent judgment, when submitted and applicable, with Host provenance."""

    case_id: Ref
    goal_id: Ref
    assignment_ref: Ref
    parent_goal_ref: Ref | None = None
    diagnosis_revision: int
    scope_revision: int
    statement: Ref
    scope: Ref | None = None
    causal_scope: CausalScope | None = None
    # Null represents the absence of an applicable Agent judgment.
    status: EvidenceAssessment | None
    authority: Literal["agent"] = "agent"
    plan_revision: int
    plan_assessment_refs: tuple[Ref, ...] = ()
    applicable_assessment_refs: tuple[Ref, ...] = ()
    basis_assessment_refs: tuple[Ref, ...] = ()
    observation_times: dict[str, AwareDatetime] = Field(default_factory=dict)
    observation_epochs: dict[str, tuple[str | None, str | None]] = Field(default_factory=dict)
    material_observation_refs: dict[str, str] = Field(default_factory=dict)
    excluded_assessments: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    reason_codes: tuple[Ref, ...] = ()
    limitations: tuple[Ref, ...] = ()
    explanation: Ref | None = None

class AssessmentStop(StrictModel):
    kind: Literal["EPISTEMIC", "RESOURCE"]
    reason_code: Ref


class InvestigationFeedback(StrictModel):
    action: Ref
    reason: Ref
    premise_refs: tuple[Ref, ...] = ()


class InvestigationProgress(StrictModel):
    gap_codes: tuple[Ref, ...] = ()
    assessment_stop: AssessmentStop | None = None
    recent_changes: tuple[Ref, ...] = ()
    acquisition_directions: tuple[InvestigationFeedback, ...] = ()
    feedback: tuple[InvestigationFeedback, ...] = ()
    completed_cycles: int = 0
    material_progress_cycles: int = 0
    consecutive_no_progress: int = 0
    repeated_actions: int = 0
    unavailable_actions: int = 0
    observation_reuses: int = 0
    physical_reads: int = 0
    unknown_physical_reads: int = 0
    skill_loads: int = 0
    skill_reuses: int = 0
    control_seconds: float = 0.0
    resource_usage: dict[str, int] = Field(default_factory=dict)


class VerificationReport(StrictModel):
    """Host terminal record. Goal coverage and current Agent judgment are independent."""

    goal_id: Ref
    case_id: Ref
    assignment_ref: Ref
    status: GoalResolutionStatus
    answer: str = Field(min_length=1)
    finding_refs: tuple[Ref, ...] = ()
    evidence_refs: tuple[Ref, ...] = ()
    discovered_object_refs: tuple[Ref, ...] = ()
    unresolved_unknown_refs: tuple[Ref, ...] = ()
    reason_codes: tuple[Ref, ...] = ()
    decision_impact: str = Field(min_length=1)

    execution_outcome: Literal["TERMINATED", "COMPLETED", "PARTIAL", "BLOCKED", "FAILED"] = "TERMINATED"
    agent_reported: bool = False
    reported_assessment_refs: tuple[Ref, ...] = ()
    cognition_refs: tuple[Ref, ...] = ()
    stop_reason: Ref
    closing_reason: Ref | None = None
    interaction_error: Ref | None = None
    goal_question: Ref | None = None
    rounds: int = Field(ge=0)
    unresolved_conditions: tuple[Ref, ...] = ()
    limitations: tuple[Ref, ...] = ()
    report_issues: tuple[VerificationReferenceIssue, ...] = ()
    evidence_reason_codes: tuple[Ref, ...] = ()
    current_finding_refs: tuple[Ref, ...] = ()
    obligations: tuple[VerificationObligation, ...] = ()
    reused_goal_ref: Ref | None = None
    contradiction_refs: tuple[Ref, ...] = ()
    observation_refs: tuple[Ref, ...] = ()
    span_refs: tuple[Ref, ...] = ()
    read_statuses: tuple[Ref, ...] = ()
    read_coverages: tuple[Coverage | None, ...] = ()
    reference_issues: tuple[VerificationReferenceIssue, ...] = ()
    accepted_assessments: tuple[AssessmentRecord, ...] = ()
    current_assessment_refs: tuple[Ref, ...] = ()
    rejected_assessments: tuple[VerificationReferenceIssue, ...] = ()
    goal_analysis: GoalAnalysis | None = None
    goal_analysis_history: tuple[GoalAnalysis, ...] = ()
    agent_assessment: GoalAssessment | None = None
    formal_stop_reason: Ref | None = None
    investigation: InvestigationProgress | None = None

    @model_validator(mode="after")
    def answered_must_be_grounded(self) -> Self:
        if self.status is GoalResolutionStatus.ANSWERED and not (self.finding_refs or self.evidence_refs):
            raise ValueError("ANSWERED requires finding or evidence references")
        return self

    @classmethod
    def from_journal(cls, payload: dict) -> Self:
        """Read reports written before assessment admission became a derived view."""
        return cls.model_validate({
            key: value for key, value in payload.items() if key != "open_assessment_status"
        })
