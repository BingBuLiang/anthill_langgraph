"""VerificationGoal is intent; Host-issued VerificationAssignment is execution authority.

Contracts are frozen Pydantic records; enforcement still belongs to the trusted Host,
Case budget ledger, and Gateway. A deserialized assignment is never proof of authority.
"""

from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import AwareDatetime, Field, PrivateAttr, StringConstraints, model_validator
from pydantic_core import PydanticCustomError

from anthill.contracts.base import StrictModel
from anthill.contracts.claims import AtomicClaim
from anthill.contracts.diagnosis import CliReadProposal, DiagnosisReadProposal, SkillLoadProposal
from anthill.contracts.enums import BudgetResource
from anthill.contracts.evidence import Coverage, EvaluationContext
from anthill.contracts.evidence_access import EvidenceAction
from anthill.contracts.scopes import InvestigationScope

Ref = Annotated[str, StringConstraints(min_length=1)]
AssessmentTier = Literal[1, 2, 3]
CausalScope = Literal[
    "POSSIBLE_CAUSE", "ACTUAL_FAULT_CONTRIBUTION", "PRIMARY_CAUSE", "SOLE_CAUSE",
    "REPAIR_SUFFICIENCY",
]
EvidenceAssessment = Literal["SUPPORTED", "REFUTED", "PROVISIONAL", "UNDETERMINED"]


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
    causal_link_refs: tuple[str, ...] = (),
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
        ("causal_link_refs", causal_link_refs),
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


def validate_assessment_scope_fields(
    *,
    assessment_tier: AssessmentTier | None,
    assessment_scope: str | None,
    causal_scope: CausalScope | None,
    assessment_conjuncts: tuple[str, ...],
) -> None:
    if (assessment_tier is None) != (assessment_scope is None):
        raise PydanticCustomError(
            "verification_assessment_class_incomplete",
            "Set assessment_tier and assessment_scope together, or omit both for a formal goal.",
        )
    if (assessment_tier == 3) != (causal_scope is not None):
        raise PydanticCustomError(
            "verification_causal_scope_mismatch",
            "Use causal_scope only with assessment_tier 3 and set both for a causal assessment.",
        )
    if assessment_conjuncts and (
        assessment_tier not in {1, 2}
        or len(set(assessment_conjuncts)) != len(assessment_conjuncts)
        or len(assessment_conjuncts) < 2
        or any(" AND " in clause for clause in assessment_conjuncts)
    ):
        raise PydanticCustomError(
            "verification_assessment_conjuncts",
            "Use distinct Tier 1 or 2 clauses, or omit assessment_conjuncts.",
        )


class _AssessmentGoal(StrictModel):
    assessment_tier: AssessmentTier | None = None
    assessment_scope: Ref | None = None
    causal_scope: CausalScope | None = None
    assessment_conjuncts: tuple[Ref, ...] = Field(default=(), max_length=8)

    @model_validator(mode="after")
    def validate_assessment_scope(self) -> Self:
        validate_assessment_scope_fields(
            assessment_tier=self.assessment_tier,
            assessment_scope=self.assessment_scope,
            causal_scope=self.causal_scope,
            assessment_conjuncts=self.assessment_conjuncts,
        )
        return self


class VerificationGoalProposal(_AssessmentGoal):
    """Agent-facing verification proposal; Host binds internal IDs, scope, and revision."""

    question: str = Field(min_length=1)
    purpose: VerificationPurpose = VerificationPurpose.CONFIRM_MECHANISM
    hypothesis_refs: tuple[Ref, ...] = ()
    critical_unknown_refs: tuple[Ref, ...] = ()
    object_refs: tuple[Ref, ...] = ()
    span_refs: tuple[Ref, ...] = Field(default=(), max_length=8)
    evidence_refs: tuple[Ref, ...] = ()
    finding_refs: tuple[Ref, ...] = ()
    expected_decision_impact: str = Field(
        default="Determine whether the targeted hypothesis mechanism holds.",
        min_length=1,
    )
    parent_goal_ref: Ref | None = None
    # A missing route source retains the legacy modeled (what-if) evaluation.
    route_input_evidence_ref: Ref | None = None
    route_input_finding_ref: Ref | None = None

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
            causal_link_refs=(),
            object_refs=self.object_refs,
            span_refs=self.span_refs,
            evidence_refs=self.evidence_refs,
            finding_refs=self.finding_refs,
            expected_decision_impact=self.expected_decision_impact,
            parent_goal_ref=self.parent_goal_ref,
            route_input_evidence_ref=self.route_input_evidence_ref,
            route_input_finding_ref=self.route_input_finding_ref,
            assessment_tier=self.assessment_tier,
            assessment_scope=self.assessment_scope,
            causal_scope=self.causal_scope,
            assessment_conjuncts=self.assessment_conjuncts,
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
    causal_link_refs: tuple[Ref, ...] = ()
    object_refs: tuple[Ref, ...] = ()
    span_refs: tuple[Ref, ...] = Field(default=(), max_length=8)
    evidence_refs: tuple[Ref, ...] = ()
    finding_refs: tuple[Ref, ...] = ()
    expected_decision_impact: str = Field(min_length=1)
    parent_goal_ref: Ref | None = None
    # A missing route source retains the legacy modeled (what-if) evaluation.
    route_input_evidence_ref: Ref | None = None
    route_input_finding_ref: Ref | None = None

    @property
    def plan_addressable_refs(self) -> frozenset[str]:
        """Diagnostic obligations a ClaimProposal can address."""
        return frozenset(self.hypothesis_refs + self.critical_unknown_refs + self.causal_link_refs)

    @model_validator(mode="after")
    def validate_purpose_and_refs(self) -> "VerificationGoal":
        _validate_goal_fields(
            purpose=self.purpose,
            hypothesis_refs=self.hypothesis_refs,
            critical_unknown_refs=self.critical_unknown_refs,
            causal_link_refs=self.causal_link_refs,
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


class VerificationGoalResult(StrictModel):
    """Verifier's proposed answer, NOT a final Diagnosis Agent root-cause decision."""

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

    @model_validator(mode="after")
    def answered_must_be_grounded(self) -> "VerificationGoalResult":
        if self.status is GoalResolutionStatus.ANSWERED and not (
            self.finding_refs or self.evidence_refs
        ):
            raise ValueError("ANSWERED requires finding or evidence references")
        return self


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
PremiseNecessity = Literal["NECESSARY", "SUFFICIENT_BRANCH", "AUXILIARY"]
RivalRelation = Literal["DEFEATER", "ALTERNATIVE", "CO_CONTRIBUTOR"]
RivalDisposition = Literal[
    "REFUTED", "WEAKENED", "UNRESOLVED", "UNOBSERVABLE", "MAY_COEXIST", "SCOPE_NARROWED",
]
LocalAssessmentJudgment = Literal["SUPPORTED", "REFUTED", "UNRESOLVED"]


class ClaimProposal(StrictModel):
    """Agent's assessment of a claim's relevance to its assigned goal."""

    claim: AtomicClaim
    role: ClaimRole
    relevance: ProposalText
    addresses_refs: tuple[ProposalText, ...] = ()
    requires_true: tuple[ProposalText, ...] = ()


class AssessmentPremise(StrictModel):
    """Agent-proposed local evidence assessment for an open or hybrid VerificationGoal.

    Never constitutes a deterministic Checker verdict, VerificationFinding, or overall
    Goal sufficiency result.
    """

    statement: ProposalText
    premise_role: PremiseRole = "FACTUAL"
    necessity: PremiseNecessity = "NECESSARY"
    alternative_group: ProposalText | None = None
    assessment: LocalAssessmentJudgment
    conclusion_scope: ProposalText | None = None
    tier: AssessmentTier | None = None
    causal_scope: CausalScope | None = None
    rival_relation: RivalRelation | None = None
    rival_disposition: RivalDisposition | None = None
    requires_premise_refs: tuple[ProposalText, ...] = Field(default=(), max_length=12)
    finding_claim: AtomicClaim | None = None
    witness_kind: Literal["EVENT", "TRANSITION", "PROPAGATION", "COMBINATION", "EXPERIMENT"] | None = None
    relative_contribution: ProposalText | None = None
    coverage_explanation: ProposalText | None = None
    absence_domain: ProposalText | None = None
    basis_refs: tuple[ProposalText, ...] = Field(default=(), max_length=8)
    span_refs: tuple[ProposalText, ...] = Field(default=(), max_length=8)
    evidence_refs: tuple[ProposalText, ...] = Field(default=(), max_length=12)
    finding_refs: tuple[ProposalText, ...] = Field(default=(), max_length=8)
    interpretation_refs: tuple[ProposalText, ...] = Field(default=(), max_length=8)
    knowledge_refs: tuple[ProposalText, ...] = Field(default=(), max_length=6)
    addresses_refs: tuple[ProposalText, ...] = Field(default=(), max_length=8)
    explanation: ProposalText
    limitations: tuple[ProposalText, ...] = Field(default=(), max_length=8)

    @model_validator(mode="after")
    def unique_refs(self) -> Self:
        if (self.tier == 3) != (self.causal_scope is not None):
            raise PydanticCustomError(
                "verification_assessment_causal_scope",
                "Tier 3 requires an explicit causal assertion scope", {"field": "causal_scope"},
            )
        if (self.necessity == "SUFFICIENT_BRANCH") != (self.alternative_group is not None):
            raise PydanticCustomError(
                "verification_assessment_alternative_group",
                "Only branch premises belong to an alternative_group", {"field": "alternative_group"},
            )
        if self.premise_role != "RIVAL_EXPLANATION" and (
            self.rival_relation is not None or self.rival_disposition is not None
        ):
            raise PydanticCustomError(
                "verification_assessment_rival_role",
                "Rival metadata requires a RIVAL_EXPLANATION premise", {"field": "role"},
            )
        if self.premise_role != "MECHANISM_WITNESS" and (
            self.witness_kind is not None or self.relative_contribution is not None
        ):
            raise PydanticCustomError(
                "verification_assessment_witness_role",
                "Witness metadata requires a MECHANISM_WITNESS premise", {"field": "role"},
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


class AssessmentProposal(AssessmentPremise):
    """Persisted proposal. Older records may carry a redundant Goal identity."""

    goal_id: ProposalText | None = None


class DirectAssessment(StrictModel):
    """Answer the assigned simple proposition using delivered material."""

    assessment: LocalAssessmentJudgment
    basis_refs: tuple[ProposalText, ...] = Field(default=(), max_length=8)
    explanation: ProposalText
    limitations: tuple[ProposalText, ...] = Field(default=(), max_length=8)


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
    proposal: AssessmentProposal
    checker_id: None = None
    admitted_at: AwareDatetime
    premise_id: Ref | None = None
    plan_revision: int = Field(default=0, ge=0)
    previous_assessment_ref: Ref | None = None
    direct_goal_answer: bool = False
    grounding_span_refs: tuple[Ref, ...] = ()
    interpretation_basis_digests: dict[str, str] = Field(default_factory=dict)


class VerificationReferenceIssue(StrictModel):
    """Host feedback for a rejected reference, separate from claim truth."""

    field: Ref
    code: Ref
    invalid_refs: tuple[Ref, ...]
    retryable: bool = True
    reference_source: Ref


class InvestigationOutcome(StrictModel):
    observation: ProposalText
    impact: ProposalText


class _ReadInvestigationAction[Request: (DiagnosisReadProposal, CliReadProposal)](StrictModel):
    request: Request
    investigation_refs: tuple[ProposalText, ...] = Field(default=(), max_length=8)
    sampling_intent: Literal["TIME_SERIES", "STATE_CHANGE", "CONFLICT"] | None = None
    material_gap: ProposalText | None = None
    expected_outcomes: tuple[InvestigationOutcome, ...] = Field(default=(), max_length=4)

    @model_validator(mode="after")
    def validate_investigation(self) -> Self:
        if self.sampling_intent and not self.request.refresh_reason:
            raise PydanticCustomError(
                "verification_sampling_requires_refresh",
                "A sampling intent requires a refresh reason", {"field": "request.refresh_reason"},
            )
        if (self.investigation_refs or self.sampling_intent) and (
            self.material_gap or self.expected_outcomes
        ):
            if (
                not self.material_gap or len(self.expected_outcomes) < 2
                or len({item.observation.strip() for item in self.expected_outcomes}) < 2
                or len({item.impact.strip() for item in self.expected_outcomes}) < 2
            ):
                raise PydanticCustomError(
                    "verification_investigation_distinct_outcomes",
                    "Describe the material gap and at least two distinct outcomes",
                    {"field": "expected_outcomes"},
                )
        return self


class ReadNetworkAction(_ReadInvestigationAction[DiagnosisReadProposal]):
    kind: Literal["READ_NETWORK"]


class ReadCliAction(_ReadInvestigationAction[CliReadProposal]):
    kind: Literal["READ_CLI"]


class InspectEvidenceAction(StrictModel):
    kind: Literal["INSPECT_EVIDENCE"]
    request: EvidenceAction


class LoadSkillAction(StrictModel):
    kind: Literal["LOAD_SKILL"]
    request: SkillLoadProposal


class EvaluateAction(StrictModel):
    kind: Literal["EVALUATE"]
    claims: list[ClaimProposal] = Field(default_factory=list)
    assessments: list[DirectAssessment | AssessmentPremise] = Field(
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


class StopAction(StrictModel):
    kind: Literal["STOP"]
    reason: ProposalText


VerificationAction = Annotated[
    ReadNetworkAction | ReadCliAction | InspectEvidenceAction | LoadSkillAction
    | EvaluateAction | DiscoverBindingAction | RetryObligationAction | StopAction,
    Field(discriminator="kind"),
]


class GoalAnalysis(StrictModel):
    """Verifier's explicit interpretation of the unchanged assigned proposition."""

    assessment_tier: AssessmentTier | None = None
    assessment_scope: Ref | None = None
    causal_scope: CausalScope | None = None
    assessment_conjuncts: tuple[Ref, ...] = Field(default=(), max_length=8)
    rationale: Ref


class VerificationTurnProposal(StrictModel):
    """One action and optional explicit analysis of the assigned proposition."""

    _model_call_id: str | None = PrivateAttr(default=None)

    action: VerificationAction
    goal_analysis: GoalAnalysis | None = None


class GoalAssessment(StrictModel):
    """Host calculation over admitted Agent judgments and a current material snapshot."""

    case_id: Ref
    goal_id: Ref
    assignment_ref: Ref
    parent_goal_ref: Ref | None = None
    diagnosis_revision: int
    scope_revision: int
    statement: Ref
    scope: Ref | None = None
    tier: AssessmentTier | None = None
    causal_scope: CausalScope | None = None
    status: EvidenceAssessment
    authority: Literal["agent"] = "agent"
    rule_version: Ref = "SEA-A3.1"
    plan_revision: int
    plan_assessment_refs: tuple[Ref, ...] = ()
    applicable_assessment_refs: tuple[Ref, ...] = ()
    basis_assessment_refs: tuple[Ref, ...] = ()
    observation_times: dict[str, AwareDatetime] = Field(default_factory=dict)
    observation_epochs: dict[str, tuple[str | None, str | None]] = Field(default_factory=dict)
    material_observation_refs: dict[str, str] = Field(default_factory=dict)
    excluded_assessments: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    premise_states: dict[str, LocalAssessmentJudgment] = Field(default_factory=dict)
    supported_required_refs: tuple[Ref, ...] = ()
    refuted_required_refs: tuple[Ref, ...] = ()
    unresolved_required_refs: tuple[Ref, ...] = ()
    relevant_premise_refs: tuple[Ref, ...] = ()
    investigation_premise_refs: tuple[Ref, ...] = ()
    branch_states: dict[str, LocalAssessmentJudgment] = Field(default_factory=dict)
    selected_branch: Ref | None = None
    witness_refs: tuple[Ref, ...] = ()
    rival_status: dict[str, str] = Field(default_factory=dict)
    current_conflict_refs: tuple[Ref, ...] = ()
    blocking_conflict_refs: tuple[Ref, ...] = ()
    conflict_reasons: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    formal_basis: dict[str, str] = Field(default_factory=dict)
    formal_status: Literal["UNKNOWN"] = "UNKNOWN"
    reason_codes: tuple[Ref, ...] = ()
    limitations: tuple[Ref, ...] = ()


class AssessmentStop(StrictModel):
    kind: Literal["SUFFICIENT", "REFUTATION", "EPISTEMIC", "RESOURCE"]
    reason_code: Ref


class InvestigationFeedback(StrictModel):
    action: Ref
    reason: Ref
    premise_refs: tuple[Ref, ...] = ()


class InvestigationProgress(StrictModel):
    gap_refs: tuple[Ref, ...] = ()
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


class VerificationReport(VerificationGoalResult):
    """Goal-level summary of committed findings, gaps and acquisition outcomes."""

    stop_reason: Ref
    goal_question: Ref | None = None
    rounds: int = Field(ge=0)
    unresolved_conditions: tuple[Ref, ...] = ()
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
    conflicting_premise_refs: tuple[Ref, ...] = ()
    rejected_assessments: tuple[VerificationReferenceIssue, ...] = ()
    open_assessment_status: Literal["NONE", "PENDING", "ADMITTED", "REJECTED"] = "NONE"
    goal_analysis: GoalAnalysis | None = None
    goal_analysis_history: tuple[GoalAnalysis, ...] = ()
    agent_assessment: GoalAssessment | None = None
    formal_stop_reason: Ref | None = None
    investigation: InvestigationProgress | None = None
