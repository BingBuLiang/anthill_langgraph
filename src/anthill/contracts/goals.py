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
from anthill.contracts.cognition import BoundRef, SubmitClaims
from anthill.contracts.diagnosis import CliReadProposal, DiagnosisReadProposal, SkillLoadProposal
from anthill.contracts.enums import BudgetResource
from anthill.contracts.evidence import Coverage, EvaluationContext
from anthill.contracts.evidence_access import EvidenceAction
from anthill.contracts.scopes import InvestigationScope, InvestigationTarget

Ref = Annotated[str, StringConstraints(min_length=1)]
CausalScope = Literal[
    "POSSIBLE_CAUSE", "ACTUAL_FAULT_CONTRIBUTION", "PRIMARY_CAUSE", "SOLE_CAUSE",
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
    object_refs: tuple[str, ...],
    evidence_refs: tuple[str, ...],
    span_refs: tuple[str, ...],
    finding_refs: tuple[str, ...],
    parent_goal_ref: str | None,
    goal_id: str | None = None,
) -> None:
    for name, refs in (
        ("hypothesis_refs", hypothesis_refs),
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


class _VerificationCoverage(StrictModel):
    conclusion_scope: Ref | None = None
    causal_scope: CausalScope | None = None
    verification_scope: VerificationScope = "PREMISE_ONLY"

class VerificationCliRead(StrictModel):
    """Request one exact read-only command for a verification objective."""

    device: Ref = Field(max_length=120)
    command: Ref = Field(max_length=240)


class VerificationGoalProposal(_VerificationCoverage):
    """Verification intent and selected targets. The Host binds IDs and authority."""

    requested_operation: Ref | None = Field(default=None, max_length=80)
    cli_reads: tuple[VerificationCliRead, ...] = Field(default=(), max_length=4)
    targets: tuple[InvestigationTarget, ...] = Field(default=(), max_length=4)
    question: str = Field(min_length=1)
    purpose: VerificationPurpose = VerificationPurpose.CONFIRM_MECHANISM
    hypothesis_refs: tuple[Ref, ...] = ()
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
            object_refs=self.object_refs,
            span_refs=self.span_refs,
            evidence_refs=self.evidence_refs,
            finding_refs=self.finding_refs,
            expected_decision_impact=self.expected_decision_impact,
            parent_goal_ref=self.parent_goal_ref,
            route_input_evidence_ref=self.route_input_evidence_ref,
            conclusion_scope=self.conclusion_scope,
            causal_scope=self.causal_scope,
            verification_scope=self.verification_scope,
        )


class VerificationGoal(_VerificationCoverage):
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
    object_refs: tuple[Ref, ...] = ()
    span_refs: tuple[Ref, ...] = Field(default=(), max_length=8)
    evidence_refs: tuple[Ref, ...] = ()
    finding_refs: tuple[Ref, ...] = ()
    expected_decision_impact: str = Field(min_length=1)
    parent_goal_ref: Ref | None = None
    # A missing route source retains the legacy modeled (what-if) evaluation.
    route_input_evidence_ref: Ref | None = None
    mechanism_subject: Ref | None = None
    mechanism_statement: Ref | None = None
    mechanism_version: int | None = Field(default=None, ge=1)
    mechanism_fault_targets: tuple[Ref, ...] = ()

    @property
    def subject_ref(self) -> str:
        return self.mechanism_subject or self.goal_id

    @property
    def proposition(self) -> str:
        return self.mechanism_statement or self.question

    @property
    def plan_addressable_refs(self) -> frozenset[str]:
        """Hypotheses within reach of this formal check."""
        return frozenset(self.hypothesis_refs)

    @model_validator(mode="after")
    def validate_purpose_and_refs(self) -> "VerificationGoal":
        _validate_goal_fields(
            purpose=self.purpose,
            hypothesis_refs=self.hypothesis_refs,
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
    claims: list[ClaimProposal] = Field(min_length=1, max_length=16)
class DiscoverBindingAction(StrictModel):
    kind: Literal["DISCOVER_BINDING"]
    token: ProposalText


class RetryObligationAction(StrictModel):
    kind: Literal["RETRY_OBLIGATION"]
    obligation_refs: tuple[ProposalText, ...] = Field(min_length=1)


VerificationStatement = Annotated[str, StringConstraints(min_length=1, max_length=1200, pattern=r"\S")]


class ReportVerification(StrictModel):
    kind: Literal["REPORT_VERIFICATION"]
    status: EvidenceAssessment | None
    rationale: VerificationStatement
    basis_refs: tuple[ProposalText, ...] = Field(default=(), max_length=12)
    unresolved: tuple[VerificationStatement, ...] = Field(default=(), max_length=8)
    incomplete: bool = False
    reviewed_report_refs: tuple[ProposalText, ...] = Field(default=(), max_length=8)


class RequestVerificationRead(StrictModel):
    kind: Literal["REQUEST_VERIFICATION_READ"]
    read: VerificationCliRead
    reason: VerificationStatement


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
    | EvaluateAction | DiscoverBindingAction | RetryObligationAction
    | RequestDiscoveryAction | ReportVerification
    | RequestVerificationRead | SubmitClaims,
    Field(discriminator="kind"),
]


class VerificationTurnProposal(StrictModel):
    """Scripted verification input for the deterministic plan entry point."""

    action: VerificationAction
class InvestigationFeedback(StrictModel):
    action: Ref
    reason: Ref


class InvestigationProgress(StrictModel):
    stop_reason: Ref | None = None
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
    report_ref: Ref | None = None
    native_invocation: Ref | None = None
    native_call_id: Ref | None = None
    conclusion: EvidenceAssessment | None = None
    rationale: VerificationStatement | None = None
    coverage: VerificationScope | None = None
    target_ref: Ref | None = None
    target_version: int | None = None
    scope_revision: int | None = None
    task_revision: int | None = None
    mechanism: Ref | None = None
    fault_targets: tuple[Ref, ...] = ()
    basis_refs: tuple[Ref, ...] = ()
    material: tuple[BoundRef, ...] = ()
    claims: tuple[BoundRef, ...] = ()
    reviewed_report_refs: tuple[Ref, ...] = ()
    status: GoalResolutionStatus | None = None
    answer: str = Field(min_length=1)
    finding_refs: tuple[Ref, ...] = ()
    evidence_refs: tuple[Ref, ...] = ()
    discovered_object_refs: tuple[Ref, ...] = ()
    reason_codes: tuple[Ref, ...] = ()
    decision_impact: str = Field(min_length=1)

    execution_outcome: Literal["COMPLETED", "PARTIAL", "BLOCKED", "FAILED"]
    agent_reported: bool = False
    stop_reason: Ref
    closing_reason: Ref | None = None
    interaction_error: Ref | None = None
    goal_question: Ref | None = None
    rounds: int = Field(ge=0)
    unresolved_conditions: tuple[Ref, ...] = ()
    limitations: tuple[Ref, ...] = ()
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
    formal_stop_reason: Ref | None = None
    investigation: InvestigationProgress | None = None

    @model_validator(mode="after")
    def answered_must_be_grounded(self) -> Self:
        if self.status is GoalResolutionStatus.ANSWERED and not (self.finding_refs or self.evidence_refs):
            raise ValueError("ANSWERED requires finding or evidence references")
        return self
