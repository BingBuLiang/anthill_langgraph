"""VerificationGoal is intent; Host-issued VerificationAssignment is execution authority.

Contracts are frozen Pydantic records; enforcement still belongs to the trusted Host,
Case budget ledger, and Gateway. A deserialized assignment is never proof of authority.
"""

from collections.abc import Mapping
from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import AwareDatetime, Field, StringConstraints, model_validator
from pydantic_core import PydanticCustomError

from anthill.contracts.base import StrictModel
from anthill.contracts.claims import AtomicClaim
from anthill.contracts.enums import BudgetResource
from anthill.contracts.evidence import Coverage, EvaluationContext
from anthill.contracts.evidence_access import EvidenceAction
from anthill.contracts.scopes import InvestigationScope

Ref = Annotated[str, StringConstraints(min_length=1)]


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


class VerificationGoalProposal(StrictModel):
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
        )


class VerificationGoal(StrictModel):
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

    # Host 批准的能力
    allowed_operations: frozenset[Ref]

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
LocalAssessmentJudgment = Literal["SUPPORTED", "REFUTED", "UNRESOLVED"]


class ClaimProposal(StrictModel):
    """Agent's assessment of a claim's relevance to its assigned goal."""

    claim: AtomicClaim
    role: ClaimRole
    relevance: ProposalText
    addresses_refs: tuple[ProposalText, ...] = ()
    requires_true: tuple[ProposalText, ...] = ()


class AssessmentProposal(StrictModel):
    """Agent-proposed local evidence assessment for an open or hybrid VerificationGoal.

    Never constitutes a deterministic Checker verdict, VerificationFinding, or overall
    Goal sufficiency result.
    """

    goal_id: ProposalText | None = None
    statement: ProposalText
    premise_role: PremiseRole = "FACTUAL"
    necessity: PremiseNecessity = "NECESSARY"
    alternative_group: ProposalText | None = None
    assessment: LocalAssessmentJudgment
    conclusion_scope: ProposalText | None = None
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
        for field, refs in (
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


class VerificationReferenceIssue(StrictModel):
    """Host feedback for a rejected reference, separate from claim truth."""

    field: Ref
    code: Ref
    invalid_refs: tuple[Ref, ...]
    retryable: bool = True
    reference_source: Ref


class _PlanEnvelope(StrictModel):
    goal_id: ProposalText
    discovery_intent: ProposalText | None = None
    inspect_evidence: EvidenceAction | None = None
    stopping_rationale: ProposalText | None = None
    retry_obligation_refs: tuple[ProposalText, ...] = ()

    def check_work(self, has_claims: bool, has_assessments: bool = False) -> None:
        has_plan_work = has_claims or has_assessments
        if self.inspect_evidence is not None:
            if (
                has_plan_work or self.discovery_intent or self.stopping_rationale
                or self.retry_obligation_refs
            ):
                raise ValueError("Separate evidence access from verification work")
            return
        if not (has_plan_work or self.discovery_intent or self.stopping_rationale
                or self.retry_obligation_refs):
            raise ValueError(
                "Plan must propose claims, assessments, discovery, or stopping"
            )
        if self.stopping_rationale and (
            has_plan_work or self.discovery_intent or self.retry_obligation_refs
        ):
            raise ValueError("Stopping proposal cannot include new work")


class VerificationPlanProposal(_PlanEnvelope):
    """Agent's proposal for Host review."""

    claims: list[ClaimProposal] = Field(default_factory=list)
    assessments: list[AssessmentProposal] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_plan(self) -> Self:
        self.check_work(bool(self.claims), bool(self.assessments))
        return self

    @staticmethod
    def parse_envelope(
        raw: Mapping[str, object],
    ) -> tuple[_PlanEnvelope, list[object], list[object]]:
        """Validate the envelope independently of individual candidates."""
        fields = dict(raw)
        claims = fields.pop("claims", [])
        assessments = fields.pop("assessments", [])
        if not isinstance(claims, list):
            raise ValueError("claims must be a JSON array")
        if not isinstance(assessments, list):
            raise ValueError("assessments must be a JSON array")
        envelope = _PlanEnvelope.model_validate(fields)
        envelope.check_work(bool(claims), bool(assessments))
        return envelope, claims, assessments


class VerificationReport(VerificationGoalResult):
    """Goal-level summary of committed findings, gaps and acquisition outcomes."""

    stop_reason: Ref
    rounds: int = Field(ge=0)
    unresolved_conditions: tuple[Ref, ...] = ()
    evidence_reason_codes: tuple[Ref, ...] = ()
    current_finding_refs: tuple[Ref, ...] = ()
    obligations: tuple[VerificationObligation, ...] = ()
    reused_goal_ref: Ref | None = None
    contradiction_refs: tuple[Ref, ...] = ()
    observation_refs: tuple[Ref, ...] = ()
    read_statuses: tuple[Ref, ...] = ()
    read_coverages: tuple[Coverage | None, ...] = ()
    reference_issues: tuple[VerificationReferenceIssue, ...] = ()
    accepted_assessments: tuple[AssessmentRecord, ...] = ()
    rejected_assessments: tuple[VerificationReferenceIssue, ...] = ()
    open_assessment_status: Literal["NONE", "PENDING", "ADMITTED", "REJECTED"] = "NONE"
