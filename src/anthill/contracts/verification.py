"""Shared verification grants, typed tool actions and execution observations."""

from typing import Annotated, Literal

from pydantic import AwareDatetime, Field, StringConstraints, model_validator

from anthill.contracts.base import StrictModel
from anthill.contracts.cognition import EvidenceAssessment as EvidenceAssessment
from anthill.contracts.cognition import SubmitClaims
from anthill.contracts.diagnosis import CliReadProposal, DiagnosisReadProposal, SkillLoadProposal
from anthill.contracts.enums import BudgetResource
from anthill.contracts.evidence_access import EvidenceAction
from anthill.contracts.scopes import InvestigationScope

Ref = Annotated[str, StringConstraints(min_length=1)]
CliCaptureAccess = Literal["ARCHIVE", "ACQUIRE_AND_ARCHIVE"]


class ResourceQuota(StrictModel):
    resource: BudgetResource
    limit: int | None = Field(strict=True, ge=0)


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
    """Host 签发的 VerificationRequestPayload 执行委派。

    定义 Verifier 可以调查什么、使用什么能力、
    消耗多少资源，以及委派的有效期限。

    本对象本身不是权限凭证。
    执行时必须由 Host 校验权威授权状态。
    """

    assignment_ref: Ref

    # 验证目标
    request_ref: Ref
    diagnosis_revision: int = Field(strict=True, ge=0)

    # Host 批准的实际调查范围
    granted_scope: InvestigationScope

    # Host 批准的只读调查操作
    observation_operations: frozenset[Ref] = frozenset()
    # Whole device capture authority for the exact command, separate from goal selectors.
    cli_capture_commands: dict[Ref, dict[Ref, CliCaptureAccess]] = Field(default_factory=dict)
    normalized_config_devices: frozenset[Ref] = frozenset()

    # Host 授权记录
    authorization_ref: Ref

    # 本次委派的局部预算
    budget: LocalBudgetGrant

    # 委派有效期
    issued_at: AwareDatetime
    expires_at: AwareDatetime

    @model_validator(mode="after")
    def verify_local_consistency(self) -> "VerificationAssignment":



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


ProposalText = Annotated[str, StringConstraints(min_length=1, pattern=r"\S")]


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


MAX_VERIFICATION_STATEMENT_LENGTH = 1200
VerificationStatement = Annotated[
    str, StringConstraints(min_length=1, max_length=MAX_VERIFICATION_STATEMENT_LENGTH, pattern=r"\S"),
]

MAX_REPORT_RATIONALE_LENGTH = 4096
ReportRationale = Annotated[
    str, StringConstraints(min_length=1, max_length=MAX_REPORT_RATIONALE_LENGTH, pattern=r"\S"),
]


class ReportVerification(StrictModel):
    kind: Literal["REPORT_VERIFICATION"]
    status: EvidenceAssessment | None
    rationale: ReportRationale = Field(
        description=f"Explain the assessment in at most {MAX_REPORT_RATIONALE_LENGTH} characters.",
    )
    basis_refs: tuple[ProposalText, ...] = Field(
        default=(), max_length=12,
        description="Use delivered applicable evidence_ref, your own source_ref or substantive evidence_id values, "
        "or delivered formal claim: IDs with a valid basis. Topology IDs are neutral only. "
        "Bare raw-cli IDs and local aliases cannot be cited.",
    )
    unresolved: tuple[VerificationStatement, ...] = Field(default=(), max_length=8)
    incomplete: bool = False
    limitations: tuple[VerificationStatement, ...] = Field(default=(), max_length=8)
    reviewed_report_refs: tuple[ProposalText, ...] = Field(
        default=(), max_length=8, description="Delivered applicable REPORT: IDs for refutations reviewed for this mechanism.",
    )


class ScopingProposal(StrictModel):
    """A question and optional focus, not a security grant."""
    question: ProposalText
    purpose: ProposalText
    focus_devices: tuple[ProposalText, ...] = ()
    context_cues: tuple[Ref, ...] = ()


class RequestDiscoveryAction(ScopingProposal):
    kind: Literal["REQUEST_DISCOVERY"]


VerificationAction = Annotated[
    ReadNetworkAction | ReadCliAction | InspectEvidenceAction | LoadSkillAction
    | RequestDiscoveryAction | ReportVerification
    | SubmitClaims,
    Field(discriminator="kind"),
]


class InvestigationFeedback(StrictModel):
    action: Ref
    reason: Ref


class InvestigationProgress(StrictModel):
    recent_changes: tuple[Ref, ...] = ()
    acquisition_directions: tuple[InvestigationFeedback, ...] = ()
    feedback: tuple[InvestigationFeedback, ...] = ()
    completed_cycles: int = 0
    material_progress_cycles: int = 0
    repeated_actions: int = 0
    unavailable_actions: int = 0
    observation_reuses: int = 0
    physical_reads: int = 0
    unknown_physical_reads: int = 0
    skill_loads: int = 0
    skill_reuses: int = 0
    control_seconds: float = 0.0
    resource_usage: dict[str, int] = Field(default_factory=dict)
