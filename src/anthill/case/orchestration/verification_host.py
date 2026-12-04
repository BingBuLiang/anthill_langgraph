"""In-process Host orchestration for a single Case's verification assignments."""

from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Protocol
from uuid import uuid4

from anthill.case.budget import BudgetLedger
from anthill.case.orchestration.assessment_projection import (
    AssessmentContext,
    project_assessment,
)
from anthill.case.orchestration.assessment_stop import finish_assessment
from anthill.case.orchestration.diagnosis_read import bind_unique_afi
from anthill.case.orchestration.verification_admission import (
    AdmissionIssue,
    AdmittedClaim,
    PlanAdmissionResult,
    _check_assignment,
    _investigation_target,
    _option_issue,
    _option_target,
    admit_verification_plan,
    claim_target_issue,
    observation_grant_target,
    observation_target,
    policy_binding_discovery,
    read_option_key,
    stable_claim_id,
)
from anthill.case.orchestration.verification_update import VerificationUpdate
from anthill.case.policies.permissions import ReadPermissionPolicy
from anthill.contracts.case import CaseRecord
from anthill.contracts.claims import AtomicClaim
from anthill.contracts.enums import BudgetResource, ObservationStatus, TruthValue
from anthill.contracts.errors import (
    BudgetExceeded,
    ContractViolation,
    PermissionDenied,
    UnsupportedCapability,
)
from anthill.contracts.evidence import EvaluationContext, EvidenceRecord
from anthill.contracts.findings import VerificationFinding
from anthill.contracts.goals import (
    AssessmentPremise,
    AssessmentRecord,
    ClaimProposal,
    DiscoverBindingAction,
    EvaluateAction,
    GoalAnalysis,
    GoalAssessment,
    GoalResolutionStatus,
    ObligationStatus,
    ObligationTransition,
    RetryObligationAction,
    VerificationAssignment,
    VerificationCognitionRecord,
    VerificationObligation,
    VerificationReferenceIssue,
    VerificationReport,
)
from anthill.contracts.network import READ_CLI, ReadRequest, ReadScope
from anthill.contracts.relations import NetworkRelation
from anthill.contracts.scopes import InvestigationScope, InvestigationTarget
from anthill.evidence.ledger import supersede_stale_evidence
from anthill.evidence.observations import ObservationRecord
from anthill.network.capabilities import READ_DEVICE_CONFIG
from anthill.network.derivation import relations_from_observation_evidence
from anthill.verification.checkers.runtime import VerificationRuntime, resolve_policy_profile
from anthill.verification.objects import RoutingPolicyIdentity
from anthill.verification.requirements import EvidenceQueryOption
from anthill.verification.truth import assertion_truth

type ReadAttemptKey = tuple[str, str | None, str | None]

# 「能力缺口」原因码：表示**本次验证在结构上无法达成**，不是"还缺证据"。
#
# 它们在义务状态机里的含义只有一种：`BLOCKED`。把这类原因落成
# `OPEN/EVIDENCE_REQUIRED` 会让协调层以为"再查一次就能解决"，于是用同一批
# 查询反复重试同一个注定失败的义务（SDO-P0.2 / 审计 R-01）。
#
# 单选一处定义：`diagnosis.py` 从这里导入并扩展，避免两层对"什么算能力缺口"
# 各有一套判据（那正是审计 R-02 指出的投影/闸门判据不一致的同类问题）。
CAPABILITY_GAP_CODES = frozenset(
    {
        "CAPABILITY_UNAVAILABLE",
        "CHECKER_UNAVAILABLE",
        "CHECKER_EXECUTION_FAILED",
        "REQUIREMENT_RULE_UNAVAILABLE",
        "UNSUPPORTED_SEMANTICS",
    }
)


_TRANSITIONS = {
    ObligationStatus.OPEN: {ObligationStatus.RUNNING, ObligationStatus.BLOCKED},
    ObligationStatus.RUNNING: {
        ObligationStatus.OPEN, ObligationStatus.DISCHARGED, ObligationStatus.BLOCKED,
    },
    ObligationStatus.DISCHARGED: {ObligationStatus.INVALIDATED},
    ObligationStatus.BLOCKED: {ObligationStatus.OPEN, ObligationStatus.RUNNING},
    ObligationStatus.INVALIDATED: {ObligationStatus.OPEN, ObligationStatus.BLOCKED},
    ObligationStatus.WAIVED: set(),
}


class _VerificationRunner(Protocol):
    async def run(self, assignment: VerificationAssignment) -> VerificationReport: ...


def goal_is_answered(
    required_claim_ids: Collection[str], findings: Iterable[VerificationFinding]
) -> bool:
    r"""判定 $\mathrm{Answered}(\gamma)$：**每一个**必需 Claim 都已有终局裁决。

    这是纯判定函数：只读 `claim_id` 与 `assertion_truth`，不依赖 Host 状态，
    因此可以被逐条用例直接钉住。

    \[
    \mathrm{Answered}(\gamma)=
    \bigwedge_{c\in \mathrm{Required}(\gamma)}
    \mathrm{Final}(f_c)
    \]

    $\mathrm{Final}$ 只接受 `TRUE` / `FALSE`：

    - `UNKNOWN`（证据不足、Checker 缺注入、白名单拒收）**不算**回答；
    - `INCONSISTENT` **不算**回答：正反依据冲突是“有明确检查结果但结论有冲突”，
      由报告状态 `CONTRADICTORY` 表达，不能被当成决定性回答；
    - 缺失 Finding 的 Claim 视为未回答。

    `Required` 为空时返回 `False`：没有决定性命题就谈不上“问题已被回答”。
    这与“停止”是两件事——预算耗尽、无合法下一步会让 Agent 停下来并报
    `UNRESOLVED` / `BLOCKED`，不能伪造成 `ANSWERED`。

    Args:
        required_claim_ids: 本 Goal 的必需 Claim 身份集合（被标为 `DECISIVE` 的那些）。
        findings: 当前仍然有效的 Finding（口径由调用方过滤：目标、EvaluationContext
            与证据活性都要已核对）。

    Returns:
        全部必需 Claim 都已终局裁决时为 `True`。
    """
    required = frozenset(required_claim_ids)
    if not required:
        return False
    by_claim: dict[str, set[TruthValue]] = {}
    for item in findings:
        by_claim.setdefault(item.claim_id, set()).add(item.assertion_truth)
    return all(by_claim.get(claim_id) in ({TruthValue.TRUE}, {TruthValue.FALSE})
               for claim_id in required)


class VerificationHost:
    def __init__(
        self,
        *,
        case: CaseRecord,
        active_scope: InvestigationScope,
        diagnosis_revision: int,
        assignments: Mapping[str, VerificationAssignment],
        budget: BudgetLedger,
        permissions: ReadPermissionPolicy,
        runtime: VerificationRuntime,
        evaluation_for: Callable[[AtomicClaim], EvaluationContext],
        discovery_reads: Mapping[str, EvidenceQueryOption] | None = None,
        parser_version: str | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        has_span: Callable[[str], bool] | None = None,
        available_finding_ids: Callable[[], Collection[str]] | None = None,
        available_interpretation_refs: Callable[[], Collection[str]] | None = None,
        grounded_interpretation_refs: Callable[[], Collection[str]] | None = None,
        available_knowledge_refs: Callable[[], Collection[str]] | None = None,
    ) -> None:
        self.case = case
        self.active_scope = active_scope
        self.diagnosis_revision = diagnosis_revision
        self._assignments = {key: item.model_copy(deep=True) for key, item in assignments.items()}
        self.revoked: set[str] = set()
        self.budget = budget
        self.permissions = permissions
        self.runtime = runtime
        self.evaluation_for = evaluation_for
        self._obligations: dict[str, dict[str, VerificationObligation]] = {}
        self._admitted: dict[str, dict[str, AdmittedClaim]] = {}
        self._assessments: dict[str, dict[str, AssessmentRecord]] = {}
        self._cognition: dict[str, tuple[VerificationCognitionRecord, ...]] = {}
        self._supplemental_cli: dict[str, dict[str, set[str]]] = {}
        self._goal_analyses: dict[str, list[GoalAnalysis]] = {}
        self._reads: dict[str, tuple[str, ReadAttemptKey, tuple[str, ...]]] = {}
        self._timeouts: dict[str, dict[ReadAttemptKey, tuple[str, ...]]] = {}
        self._attempted: dict[str, set[ReadAttemptKey]] = {}
        self._retried: dict[str, set[ReadAttemptKey]] = {}
        self._retry_requested: dict[str, dict[ReadAttemptKey, set[str]]] = {}
        self._discovery_reads = {
            key: option.model_copy(deep=True) for key, option in (discovery_reads or {}).items()
        }
        if parser_version is not None and parser_version not in runtime.parser_versions:
            raise ValueError("Host parser version must be approved by the runtime")
        self.parser_version = parser_version
        self.now = now
        self._has_span = has_span
        self._available_finding_ids = available_finding_ids
        self._available_interpretation_refs = available_interpretation_refs
        self._grounded_interpretation_refs = grounded_interpretation_refs
        self._available_knowledge_refs = available_knowledge_refs
        self._resolve_assessment_evidence: Callable[[str, str], None] | None = None
        self._resolve_assessment_span: Callable[[str, str], None] | None = None
        self._assessment_finding_check: Callable[[AssessmentPremise], bool] | None = None
        self._interpretation_span_refs: Callable[[], Mapping[str, Collection[str]]] | None = None
        self._interpretation_basis_digests: Callable[[], Mapping[str, str]] | None = None
        self._assessment_span_basis: Callable[[str], bool] | None = None
        self._assessment_window: Callable[[str], str] | None = None
        self._delivered_evidence_refs: Callable[[], Collection[str]] | None = None
        self._delivered_finding_claims: Callable[[], Mapping[str, AtomicClaim]] | None = None
        self._assessment_context: Callable[
            [tuple[AssessmentRecord, ...], datetime], AssessmentContext
        ] | None = None
        self._access_budgets: dict[str, BudgetLedger] = {}
        self._report_spans: dict[str, set[str]] = {}
        self._usage: dict[str, dict[BudgetResource, int]] = {}
        self.reports: dict[str, VerificationReport] = {}
        self._finding_claims: dict[str, AtomicClaim] = {}
        self._relations: dict[str, NetworkRelation] = {}

    async def delegate(self, assignment_ref: str, agent: _VerificationRunner) -> VerificationReport:
        assignment = self._assignments.get(assignment_ref)
        if assignment is None:
            raise PermissionDenied("ASSIGNMENT_NOT_FOUND")
        self._check(assignment)
        report = await agent.run(assignment.model_copy(deep=True))
        if report.assignment_ref != assignment_ref:
            raise PermissionDenied("VERIFICATION_REPORT_MISMATCH")
        return self.receive_report(report)

    def _check(self, assignment: VerificationAssignment) -> None:
        authoritative = self._assignments.get(assignment.assignment_ref)
        issue = _check_assignment(
            assignment.assignment_ref,
            authoritative,
            self.revoked,
            self.case,
            self.active_scope,
            self.diagnosis_revision,
            self.now(),
        )
        if issue is not None:
            raise PermissionDenied(issue.code)
        if authoritative is not None and authoritative.goal.goal_id != assignment.goal.goal_id:
            raise PermissionDenied("GOAL_MISMATCH")
        if authoritative != assignment:
            raise PermissionDenied("ASSIGNMENT_MISMATCH")

    def begin(self, assignment: VerificationAssignment) -> None:
        self._check(assignment)
        lease = assignment.budget.lease_ref
        if lease in self._usage or lease not in self.budget.reservations:
            raise PermissionDenied("ASSIGNMENT_LEASE_UNAVAILABLE")
        self._usage[lease] = {}

    def close(self, assignment: VerificationAssignment) -> None:
        for item in self.obligations(assignment):
            if item.status is ObligationStatus.RUNNING:
                self._transition(assignment, item.claim_id, ObligationStatus.BLOCKED,
                                 "EXECUTION_INTERRUPTED")
        lease = assignment.budget.lease_ref
        if lease not in self._usage:
            return
        usage = self._usage[lease]
        if (local := self._access_budgets.pop(lease, None)) is not None:
            usage.update(local.used)
        for request_id, pending in tuple(self._reads.items()):
            if pending[0] == assignment.assignment_ref:
                del self._reads[request_id]
        if lease in self.budget.reservations or any(usage.values()):
            self.budget.commit(lease, usage)
        del self._usage[lease]

    def remaining_seconds(self, assignment: VerificationAssignment) -> float:
        self._check(assignment)
        if assignment.budget.lease_ref not in self.budget.reservations:
            raise PermissionDenied("ASSIGNMENT_LEASE_UNAVAILABLE")
        deadline = min(
            assignment.expires_at,
            assignment.budget.deadline_at,
            assignment.issued_at + timedelta(seconds=assignment.budget.wall_time_seconds),
        )
        return max(0.0, (deadline - self.now()).total_seconds())

    def has_cli_capture_grant(
        self, assignment: VerificationAssignment, request: ReadRequest,
    ) -> bool:
        target = InvestigationTarget(device=request.device)
        return (
            request.operation == READ_CLI
            and request.scope == ReadScope()
            and set(request.args) == {"command"}
            and isinstance(request.args["command"], str)
            and self.active_scope.admits(target)
            and (
                request.args["command"] in assignment.cli_capture_commands.get(request.device, {})
                or self.has_supplemental_cli(assignment, request.device, request.args["command"])
            )
        )

    def has_supplemental_cli(self, assignment: VerificationAssignment, device: str, command: str) -> bool:
        return command in self._supplemental_cli.get(assignment.assignment_ref, {}).get(device, ())

    def grant_cli(self, assignment: VerificationAssignment, request: ReadRequest, persist: Callable[[], None]) -> bool:
        self.authorize_turn(assignment)
        command = request.args.get("command")
        if (
            request.operation != READ_CLI or request.scope != ReadScope()
            or request.case_id != assignment.goal.case_id or not isinstance(command, str)
            or set(request.args) != {"command"} or READ_CLI not in assignment.observation_operations
            or request.device not in assignment.granted_scope.devices
            or not self.active_scope.admits(InvestigationTarget(device=request.device))
        ):
            raise PermissionDenied("CLI_CAPTURE_OUTSIDE_ASSIGNMENT")
        self.permissions.check(self.case.task, request)
        if self.permits_acquisition(assignment, request):
            return False
        persist()
        self._supplemental_cli.setdefault(assignment.assignment_ref, {}).setdefault(
            request.device, set(),
        ).add(command)
        return True

    def permits_observation(
        self, assignment: VerificationAssignment, request: ReadRequest,
    ) -> bool:
        if (
            request.case_id != self.case.case_id
            or assignment.assignment_ref in self.revoked
            or self._assignments.get(assignment.assignment_ref) != assignment
            or assignment.granted_scope.revision != self.active_scope.revision
            or assignment.granted_scope.task_contract_revision != self.case.task.revision
        ):
            return False
        if request.operation not in assignment.observation_operations:
            return False
        try:
            self.permissions.check(self.case.task, request)
        except (PermissionDenied, ContractViolation, UnsupportedCapability):
            return False
        if self.has_cli_capture_grant(assignment, request):
            return True
        target = observation_target(request)
        if (
            request.operation == READ_DEVICE_CONFIG and target is not None
            and request.args == {"section": "bgp"}
            and request.device in assignment.normalized_config_devices
        ):
            return self.active_scope.observes(request.device)
        if target is None or not self.active_scope.observes(target.device):
            return False
        return any(
            observation_grant_target(request.operation, granted).matches_exactly(target)
            for granted in assignment.granted_scope.targets
        ) and (
            not self.active_scope.targets or any(
                observation_grant_target(request.operation, granted).matches_exactly(target)
                for granted in self.active_scope.targets
            )
        )

    def permits_acquisition(self, assignment: VerificationAssignment, request: ReadRequest) -> bool:
        if not self.permits_observation(assignment, request):
            return False
        if request.operation != READ_CLI:
            return True
        target = InvestigationTarget(device=request.device)
        command = request.args.get("command")
        return assignment.granted_scope.contains_exact_target(target) or (
            isinstance(command, str)
            and (
                assignment.cli_capture_commands.get(request.device, {}).get(command) == "ACQUIRE_AND_ARCHIVE"
                or self.has_supplemental_cli(assignment, request.device, command)
            )
        )

    def executable_read_targets(
        self, assignment: VerificationAssignment, *,
        cli_candidates: Callable[[str], tuple[str, ...]] = lambda _: (),
        admit_cli: Callable[[ReadRequest], tuple] | None = None,
        require_network_view: Callable[[ReadRequest], None] = lambda _: None,
    ) -> dict[str, list[dict]]:
        """Use the same selector and policy checks as observation admission."""
        result = {}
        registry = self.runtime.resolver.capabilities
        for operation in sorted(assignment.observation_operations):
            if operation == READ_CLI and admit_cli is not None:
                options = []
                for device in sorted(assignment.granted_scope.devices):
                    exact = tuple(
                        command for command, access in
                        assignment.cli_capture_commands.get(device, {}).items()
                        if access == "ACQUIRE_AND_ARCHIVE"
                    )
                    supplemental = sorted(self._supplemental_cli.get(
                        assignment.assignment_ref, {},
                    ).get(device, ()))
                    commands = (*exact, *supplemental, *(
                        cli_candidates(device)
                        if assignment.granted_scope.contains_exact_target(
                            InvestigationTarget(device=device),
                        )
                        else ()
                    ))
                    for command in dict.fromkeys(commands):
                        request = ReadRequest(
                            case_id=self.case.case_id, request_id="projection",
                            device=device, operation=READ_CLI, args={"command": command},
                        )
                        try:
                            request, _ = admit_cli(request)
                        except (PermissionDenied, ContractViolation, UnsupportedCapability):
                            continue
                        if self.permits_acquisition(assignment, request):
                            options.append({
                                "device": device, "scope": {}, "args": request.args,
                                "binding": (
                                    "EXACT_CLI_CAPTURE" if command in exact else "DEVICE_SCOPE"
                                ),
                            })
                if options:
                    result[operation] = options
                continue
            targets = assignment.granted_scope.targets
            if operation == READ_DEVICE_CONFIG:
                targets = (*targets, *(InvestigationTarget(device=device)
                                      for device in sorted(assignment.normalized_config_devices)))
            sections = (
                sorted(self.case.task.allowed_config_sections)
                if operation == READ_DEVICE_CONFIG else [None]
            )
            options = []
            for granted in targets:
                target = observation_grant_target(operation, granted)
                selectors = target.model_dump(exclude_none=True, exclude={"device"})
                scope = ReadScope(**{
                    key: selectors.pop(key) for key in ReadScope.model_fields if key in selectors
                })
                if operation == READ_CLI and selectors:
                    continue
                for section in sections:
                    args = {**selectors, "section": section} if section else selectors
                    request = bind_unique_afi(ReadRequest(
                        case_id=self.case.case_id, request_id="projection",
                        task_ref=assignment.assignment_ref, device=target.device,
                        operation=operation, scope=scope, args=args,
                    ))
                    if not self.permits_observation(assignment, request):
                        continue
                    if operation != READ_CLI:
                        try:
                            registry.get(operation).validate_request(request)
                            require_network_view(request)
                        except (ContractViolation, UnsupportedCapability):
                            continue
                    option = {
                        "device": target.device,
                        "scope": request.scope.model_dump(mode="json", exclude_none=True),
                        "args": args,
                        "binding": "NORMALIZED_CONFIG_GRANT"
                        if operation == READ_DEVICE_CONFIG and target.device in assignment.normalized_config_devices
                        else "EXACT_ASSIGNMENT_TARGET",
                    }
                    if option not in options:
                        options.append(option)
            if options:
                result[operation] = options
        return result

    def authorize_turn(self, assignment: VerificationAssignment) -> None:
        self._check(assignment)
        lease = assignment.budget.lease_ref
        if lease not in self._usage or lease not in self.budget.reservations:
            raise PermissionDenied("ASSIGNMENT_LEASE_UNAVAILABLE")

    def charge_model_call(self, assignment: VerificationAssignment) -> None:
        self._charge(assignment, BudgetResource.LLM_CALL)

    def charge_read(self, assignment: VerificationAssignment, request: ReadRequest) -> None:
        self._check(assignment)
        if request.task_ref != assignment.assignment_ref or not self.permits_acquisition(
            assignment, request,
        ):
            raise PermissionDenied("OBSERVATION_OUTSIDE_ASSIGNMENT")
        resource = BudgetResource.NETWORK_READ
        if self._remaining(assignment, resource) <= 0:
            case_remaining = (
                self.budget.limits.get(resource, 0) - self.budget.used.get(resource, 0)
                - self._usage[assignment.budget.lease_ref].get(resource, 0)
            )
            reason = (
                "NETWORK_READ_CASE_EXHAUSTED" if case_remaining <= 0
                else "NETWORK_READ_ASSIGNMENT_EXHAUSTED"
            )
            raise BudgetExceeded(reason)
        self._charge(assignment, resource)

    def refund_read(self, assignment: VerificationAssignment) -> None:
        self._usage[assignment.budget.lease_ref][BudgetResource.NETWORK_READ] -= 1

    def access_budget(
        self, assignment: VerificationAssignment, resources: Collection[BudgetResource],
    ) -> BudgetLedger:
        """Partition the already-reserved lease for synchronous EvidenceAccess."""
        self._check(assignment)
        lease = assignment.budget.lease_ref
        if lease not in self._access_budgets:
            self._access_budgets[lease] = BudgetLedger({
                item.resource: item.limit for item in assignment.budget.quotas
                if item.resource in resources
            })
        return self._access_budgets[lease]

    def note_spans(self, assignment: VerificationAssignment, refs: Iterable[str]) -> None:
        self._check(assignment)
        self._report_spans.setdefault(assignment.assignment_ref, set()).update(refs)

    def report_spans(self, assignment: VerificationAssignment) -> tuple[str, ...]:
        refs = self._report_spans.get(assignment.assignment_ref, set()) | {
            ref for row in self.assessments(assignment) for ref in row.grounding_span_refs
        }
        return tuple(sorted(refs))

    def _dependency_issue(
        self, assignment: VerificationAssignment, index: int, claim_id: str,
        proposal: ClaimProposal,
    ) -> AdmissionIssue | None:
        states = self._obligations.get(assignment.assignment_ref, {})
        earlier = {item.obligation_id for key, item in states.items() if key != claim_id}
        refs = proposal.requires_true
        invalid = tuple(ref for ref in refs if ref not in earlier)
        previous = states.get(claim_id)
        if not invalid and len(set(refs)) == len(refs) and (
            previous is None or set(refs) == set(previous.requires_true)
        ):
            return None
        return AdmissionIssue(
            "INVALID_OBLIGATION_DEPENDENCY",
            "Use earlier Host-issued obligation refs and preserve admitted dependencies.",
            index,
            reference_issue=VerificationReferenceIssue(
                field=f"action.claims[{index}].requires_true",
                code="INVALID_OBLIGATION_DEPENDENCY",
                invalid_refs=invalid or refs,
                reference_source="progress.obligations for this assignment",
            ),
        )

    def set_assessment_context(
        self,
        *,
        has_span: Callable[[str], bool] | None = None,
        available_finding_ids: Callable[[], Collection[str]] | None = None,
        available_interpretation_refs: Callable[[], Collection[str]] | None = None,
        grounded_interpretation_refs: Callable[[], Collection[str]] | None = None,
        available_knowledge_refs: Callable[[], Collection[str]] | None = None,
        resolve_evidence: Callable[[str, str], None] | None = None,
        resolve_span: Callable[[str, str], None] | None = None,
        finding_check: Callable[[AssessmentPremise], bool] | None = None,
        span_basis: Callable[[str], bool] | None = None,
        assessment_window: Callable[[str], str] | None = None,
        delivered_evidence_refs: Callable[[], Collection[str]] | None = None,
        delivered_finding_claims: Callable[[], Mapping[str, AtomicClaim]] | None = None,
        interpretation_span_refs: Callable[[], Mapping[str, Collection[str]]] | None = None,
        interpretation_basis_digests: Callable[[], Mapping[str, str]] | None = None,
        aggregation_context: Callable[
            [tuple[AssessmentRecord, ...], datetime], AssessmentContext
        ] | None = None,
    ) -> None:
        """Bind Host-authoritative context callbacks for AssessmentPremise admission."""
        self._resolve_assessment_evidence = resolve_evidence
        self._resolve_assessment_span = resolve_span
        self._assessment_finding_check = finding_check
        self._assessment_span_basis = span_basis
        self._assessment_window = assessment_window
        self._delivered_evidence_refs = delivered_evidence_refs
        self._delivered_finding_claims = delivered_finding_claims
        self._interpretation_span_refs = interpretation_span_refs
        self._interpretation_basis_digests = interpretation_basis_digests
        self._assessment_context = aggregation_context
        if has_span is not None:
            self._has_span = has_span
        if available_finding_ids is not None:
            self._available_finding_ids = available_finding_ids
        if available_interpretation_refs is not None:
            self._available_interpretation_refs = available_interpretation_refs
        if grounded_interpretation_refs is not None:
            self._grounded_interpretation_refs = grounded_interpretation_refs
        if available_knowledge_refs is not None:
            self._available_knowledge_refs = available_knowledge_refs

    def goal_analysis(self, assignment: VerificationAssignment) -> GoalAnalysis | None:
        history = self._goal_analyses.get(assignment.assignment_ref, ())
        return history[-1].model_copy(deep=True) if history else None

    def goal_analysis_history(self, assignment: VerificationAssignment) -> tuple[GoalAnalysis, ...]:
        return tuple(
            row.model_copy(deep=True)
            for row in self._goal_analyses.get(assignment.assignment_ref, ())
        )

    def admit_goal_analysis(self, assignment: VerificationAssignment, analysis: GoalAnalysis) -> None:
        self.authorize_turn(assignment)
        original = assignment.goal
        previous = self.goal_analysis(assignment)
        submitted = analysis.model_dump(exclude={"rationale"}, exclude_unset=True)
        fields = (previous or original).model_dump(
            include={"assessment_scope", "causal_scope"},
        )
        fields.update(submitted)
        for key, value in fields.items():
            assigned = getattr(original, key)
            if assigned is not None and assigned != value:
                raise ContractViolation(
                    "GOAL_ANALYSIS_CONFLICTS_WITH_ASSIGNED_GOAL: "
                    f"{key}={value!r}; assigned {key}={assigned!r}. "
                    "Omit assigned fields when revising the rationale."
                )
        normalized = GoalAnalysis(rationale=analysis.rationale, **fields)
        if normalized != previous:
            self._goal_analyses.setdefault(assignment.assignment_ref, []).append(normalized)

    def assessments(self, assignment: VerificationAssignment) -> tuple[AssessmentRecord, ...]:
        """Return Host-admitted assessments for the given assignment."""
        records = self._assessments.get(assignment.assignment_ref, {})
        return tuple(item.model_copy(deep=True) for item in records.values())

    def current_assessments(
        self, assignment: VerificationAssignment,
    ) -> tuple[AssessmentRecord, ...]:
        return tuple(row for row in {
            row.premise_id: row for row in self.assessments(assignment)
        }.values() if not row.withdrawn)

    def cognition(self, assignment: VerificationAssignment) -> tuple[VerificationCognitionRecord, ...]:
        return self._cognition.get(assignment.assignment_ref, ())

    def current_cognition(self, assignment: VerificationAssignment) -> tuple[VerificationCognitionRecord, ...]:
        rows = self.cognition(assignment)
        retired = {row.supersedes for row in rows if row.supersedes}
        retired.update(row.ref for row in rows if row.withdrawn)
        while True:
            invalid = {row.ref for row in rows if retired.intersection(row.basis_refs)}
            if invalid <= retired:
                return tuple(row for row in rows if row.ref not in retired)
            retired.update(invalid)

    def commit_update(
        self, assignment: VerificationAssignment, update: VerificationUpdate, persist: Callable[[], None],
    ) -> bool:
        self.authorize_turn(assignment)
        key = assignment.assignment_ref
        prior_records = self._assessments.get(key, {})
        prior_cognition = self.cognition(assignment)
        if update.assessments == tuple(prior_records.values()) and update.cognition == prior_cognition:
            return False
        self._assessments[key] = {row.assessment_id: row for row in update.assessments}
        self._cognition[key] = update.cognition
        try:
            persist()
        except BaseException:
            self._assessments[key] = prior_records
            self._cognition[key] = prior_cognition
            raise
        return True

    def assessment_projection(self, assignment: VerificationAssignment) -> GoalAssessment | None:
        if self._assignments.get(assignment.assignment_ref) != assignment:
            raise PermissionDenied("ASSIGNMENT_MISMATCH")
        records = self.assessments(assignment)
        if (
            not records
            and assignment.goal.causal_scope is None
            and self.goal_analysis(assignment) is None
            and assignment.allow_decisive_claims
        ):
            return None
        context = (
            self._assessment_context(records, self.now())
            if self._assessment_context else AssessmentContext(self.active_scope.revision, False)
        )
        if (
            assignment.assignment_ref in self.revoked
            or assignment.granted_scope.revision != self.active_scope.revision
            or assignment.granted_scope.task_contract_revision != self.case.task.revision
        ):
            context = replace(context, assignment_applicable=False)
        return project_assessment(
            assignment, records, context, self.goal_analysis(assignment), self.cognition(assignment),
        )

    def _current_finding_ids(self, assignment: VerificationAssignment) -> frozenset[str]:
        ids = {
            finding.finding_id
            for finding_id, claim in self._finding_claims.items()
            if (finding := self.runtime.committed_finding(finding_id)) is not None
            and self.current_findings(assignment, ((claim, finding),))
        }
        if self._available_finding_ids is not None:
            ids.update(self._available_finding_ids())
        return frozenset(ids)

    def admit(
        self, assignment: VerificationAssignment, action: EvaluateAction
    ) -> PlanAdmissionResult:
        self.authorize_turn(assignment)
        analysis = self.goal_analysis(assignment)
        assignments = self._assignments
        if analysis is not None:
            effective_goal = assignment.goal.model_copy(
                update=analysis.model_dump(exclude={"rationale"}),
            )
            assignments = {**assignments, assignment.assignment_ref: assignment.model_copy(
                update={"goal": effective_goal},
            )}
        result = admit_verification_plan(
            action,
            assignment_ref=assignment.assignment_ref,
            assignments=assignments,
            revoked_assignment_refs=self.revoked,
            case=self.case,
            diagnosis_revision=self.diagnosis_revision,
            active_scope=self.active_scope,
            now=self.now(),
            case_budget=self.budget,
            permissions=self.permissions,
            checker_ids=self.runtime.checker_ids,
            resolver=self.runtime.resolver,
            evaluation_for=self.evaluation_for,
            parser_version=self.parser_version,
            profiles=self.runtime.profiles,
            approved_parsers=self.runtime.parser_versions,
            available_evidence=self.runtime.ledger.active_for_case(self.case.case_id),
            evidence_for=lambda subject, args, evaluation: (
                record for record in self.runtime.prepare_evidence(
                    subject, args, evaluation, case_id=self.case.case_id,
                )[0] if record.parser_version in self.runtime.parser_versions
            ),
            dependency_issue=lambda index, claim_id, claim: self._dependency_issue(
                assignment, index, claim_id, claim,
            ),
            can_reuse=lambda claim_id, evaluation: self._can_reuse(
                assignment, claim_id, evaluation,
            ),
            lease_usage=self._usage[assignment.budget.lease_ref],
            assessment_history=self.assessments(assignment),
            resolve_assessment_evidence=self._resolve_assessment_evidence,
            resolve_assessment_span=self._resolve_assessment_span,
            assessment_finding_check=self._assessment_finding_check,
            assessment_span_basis=self._assessment_span_basis,
            assessment_window=self._assessment_window,
            delivered_evidence_refs=(
                self._delivered_evidence_refs() if self._delivered_evidence_refs else None
            ),
            delivered_finding_claims=(
                self._delivered_finding_claims() if self._delivered_finding_claims else None
            ),
            interpretation_span_refs=(
                self._interpretation_span_refs() if self._interpretation_span_refs else None
            ),
            interpretation_basis_digests=(
                self._interpretation_basis_digests()
                if self._interpretation_basis_digests else None
            ),
            has_span=self._has_span,
            available_finding_ids=self._current_finding_ids(assignment),
            available_interpretation_refs=(
                self._available_interpretation_refs()
                if self._available_interpretation_refs is not None
                else ()
            ),
            grounded_interpretation_refs=(
                self._grounded_interpretation_refs()
                if self._grounded_interpretation_refs is not None
                else ()
            ),
            available_knowledge_refs=(
                self._available_knowledge_refs()
                if self._available_knowledge_refs is not None
                else ()
            ),
        )
        if result.plan_error is not None:
            return result
        return self._register_admission(assignment, result, action)

    def _can_reuse(
        self, assignment: VerificationAssignment, claim_id: str, evaluation: EvaluationContext,
    ) -> bool:
        states = self._obligations.get(assignment.assignment_ref, {})
        item = states.get(claim_id)
        if item is None:
            return False
        self._refresh_current(assignment, item)
        return (
            states[claim_id].status is ObligationStatus.DISCHARGED
            and item.evaluation == evaluation
        )

    def _register_admission(
        self, assignment: VerificationAssignment, result: PlanAdmissionResult,
        action: EvaluateAction,
    ) -> PlanAdmissionResult:
        states = self._obligations.setdefault(assignment.assignment_ref, {})
        admitted = self._admitted.setdefault(assignment.assignment_ref, {})
        accepted = []
        for item in result.accepted:
            previous = states.get(item.claim_id)
            refs = item.proposal.requires_true
            role = item.proposal.role
            if (previous and previous.role == "DECISIVE") or any(
                duplicate.claim_id == item.claim_id and duplicate.proposal.role == "DECISIVE"
                and set(duplicate.proposal.requires_true) == set(refs)
                for duplicate in result.deduplicated
            ):
                role = "DECISIVE"
            if role != item.proposal.role:
                item = replace(item, proposal=item.proposal.model_copy(update={"role": role}))
            if previous is None:
                identity = "\0".join((
                    self.case.case_id, assignment.goal.goal_id, assignment.assignment_ref,
                    item.claim_id,
                ))
                states[item.claim_id] = VerificationObligation(
                    obligation_id=f"ob-{sha256(identity.encode()).hexdigest()}",
                    goal_id=assignment.goal.goal_id, assignment_ref=assignment.assignment_ref,
                    claim_id=item.claim_id, role=role, evaluation=item.evaluation,
                    requires_true=refs, reason_code="ADMITTED",
                    transitions=(ObligationTransition(
                        previous=None, status=ObligationStatus.OPEN, reason_code="ADMITTED",
                        basis_ref=assignment.authorization_ref, recorded_at=self.now(),
                    ),),
                )
            else:
                self._refresh_current(assignment, previous)
                previous = states[item.claim_id]
                if previous.evaluation != item.evaluation:
                    if previous.status is ObligationStatus.DISCHARGED:
                        self._transition(
                            assignment, item.claim_id, ObligationStatus.INVALIDATED,
                            "CONTEXT_CHANGED", basis_ref=previous.finding_ref, finding_ref=None,
                        )
                    self._transition(
                        assignment, item.claim_id, ObligationStatus.OPEN, "CONTEXT_REVISED",
                        evaluation=item.evaluation, role=role, finding_ref=None,
                        basis_ref=(
                            item.evaluation.semantics_profile_digest or assignment.authorization_ref
                        ),
                    )
                elif previous.role != role:
                    self._transition(assignment, item.claim_id, previous.status, "ROLE_REVISED",
                                     role=role, basis_ref=assignment.authorization_ref)
                elif previous.status is ObligationStatus.INVALIDATED or (
                    previous.status is ObligationStatus.BLOCKED
                    and not previous.reason_code.startswith("DEPENDENCY_")
                    and admitted[item.claim_id].evidence_plan != item.evidence_plan
                ):
                    self._transition(
                        assignment, item.claim_id, ObligationStatus.OPEN, "READMITTED",
                        basis_ref=assignment.authorization_ref,
                    )
            admitted[item.claim_id] = replace(
                item, proposal=item.proposal.model_copy(deep=True),
                evidence_plan=item.evidence_plan.model_copy(deep=True),
            )
            accepted.append(item)
        # Earlier obligations keep their identity and Finding history.
        if result.blocked:
            for issue in result.blocked:
                if issue.index is None:
                    continue
                candidate = action.claims[issue.index]
                for item in admitted.values():
                    if item.proposal.claim == candidate.claim:
                        self._refresh_current(assignment, states[item.claim_id])
                        if states[item.claim_id].status is not ObligationStatus.DISCHARGED:
                            self._transition(
                                assignment, item.claim_id, ObligationStatus.BLOCKED, issue.code,
                            )

        if result.accepted_assessments:
            stored = self._assessments.setdefault(assignment.assignment_ref, {})
            for rec in result.accepted_assessments:
                stored.setdefault(rec.assessment_id, rec.model_copy(deep=True))
        return replace(result, accepted=tuple(accepted))

    def _transition(
        self, assignment: VerificationAssignment, claim_id: str, status: ObligationStatus,
        reason: str, *, basis_ref: str | None = None, **updates: object,
    ) -> None:
        states = self._obligations[assignment.assignment_ref]
        previous = states[claim_id]
        if (
            previous.status is status and previous.reason_code == reason
            and previous.transitions[-1].basis_ref == basis_ref and not updates
        ):
            return
        if status is not previous.status and status not in _TRANSITIONS[previous.status]:
            raise ContractViolation(f"Illegal obligation transition {previous.status} → {status}")
        event = ObligationTransition(
            previous=previous.status, status=status, reason_code=reason,
            basis_ref=basis_ref, recorded_at=self.now(),
        )
        states[claim_id] = previous.model_copy(update={
            "status": status, "reason_code": reason,
            "transitions": (*previous.transitions, event), **updates,
        })

    def _refresh_current(
        self, assignment: VerificationAssignment, item: VerificationObligation,
    ) -> None:
        if item.status is not ObligationStatus.DISCHARGED:
            return
        admitted = self._admitted[assignment.assignment_ref][item.claim_id]
        finding = self.runtime.committed_finding(item.finding_ref) if item.finding_ref else None
        dependency, dependency_ref = self._dependency_state(assignment, item)
        reason = dependency
        if reason is None and (
            issue := self._claim_target_issue(assignment, admitted.proposal.claim)
        ):
            reason = "SCOPE_REVISED" if issue.code == "OUT_OF_GRANTED_SCOPE" else issue.code
        if reason is None and (finding is None or not self._is_current_evaluation(
            admitted.proposal.claim, finding
        )):
            reason = "FINDING_CONTEXT_CHANGED"
        if reason:
            self._transition(
                assignment, item.claim_id, ObligationStatus.INVALIDATED, reason,
                basis_ref=dependency_ref or item.finding_ref, finding_ref=None,
            )

    def revise_scope(
        self, scope: InvestigationScope,
    ) -> tuple[VerificationObligation, ...]:
        """Retire grants superseded by a Host-approved scope revision."""
        if scope.case_id != self.case.case_id or scope.revision <= self.active_scope.revision:
            raise PermissionDenied("INVALID_SCOPE_REVISION")
        self.active_scope = scope
        revised = []
        for assignment in self._assignments.values():
            self.revoked.add(assignment.assignment_ref)
            for item in self._obligations.get(assignment.assignment_ref, {}).values():
                status = (
                    ObligationStatus.INVALIDATED
                    if item.status in (ObligationStatus.DISCHARGED, ObligationStatus.INVALIDATED)
                    else ObligationStatus.BLOCKED
                )
                self._transition(
                    assignment, item.claim_id, status, "SCOPE_REVISED",
                    basis_ref=f"{scope.scope_id}@{scope.revision}", finding_ref=None,
                )
            revised.extend(self.obligations(assignment))
        return tuple(revised)

    def obligations(self, assignment: VerificationAssignment) -> tuple[VerificationObligation, ...]:
        states = self._obligations.get(assignment.assignment_ref, {})
        for item in tuple(states.values()):
            self._refresh_current(assignment, item)
        return tuple(item.model_copy(deep=True) for item in states.values())

    def refresh_obligations(self) -> tuple[VerificationObligation, ...]:
        """Expose transitions caused by a later change in current Finding applicability."""
        revised = []
        for assignment in self._assignments.values():
            previous = self._obligations.get(assignment.assignment_ref, {}).copy()
            revised.extend(
                item for item in self.obligations(assignment)
                if item != previous[item.claim_id]
            )
        return tuple(revised)

    def refresh(
        self, assignment: VerificationAssignment, *, obligation_refs: frozenset[str] | None = None,
    ) -> PlanAdmissionResult:
        """Re-run normal admission for the active assignment's canonical proposals."""
        admitted = self._admitted.get(assignment.assignment_ref, {})
        states = self._obligations.get(assignment.assignment_ref, {})
        proposals = [
            item.proposal for claim_id, item in admitted.items()
            if obligation_refs is None or states[claim_id].obligation_id in obligation_refs
        ]
        if not proposals:
            return PlanAdmissionResult(goal_id=assignment.goal.goal_id)
        return self.admit(
            assignment, EvaluateAction(kind="EVALUATE", claims=proposals)
        )

    def _dependency_state(
        self, assignment: VerificationAssignment, item: VerificationObligation,
    ) -> tuple[str | None, str | None]:
        refs = set(item.requires_true)
        if not refs:
            return None, None
        basis = None
        for predecessor in self._obligations[assignment.assignment_ref].values():
            if predecessor.obligation_id not in refs:
                continue
            self._refresh_current(assignment, predecessor)
            predecessor = self._obligations[assignment.assignment_ref][predecessor.claim_id]
            if predecessor.status is not ObligationStatus.DISCHARGED or not predecessor.finding_ref:
                return "DEPENDENCY_PENDING", predecessor.obligation_id
            finding = self.runtime.committed_finding(predecessor.finding_ref)
            if finding is None or finding.assertion_truth is not TruthValue.TRUE:
                return "DEPENDENCY_NOT_TRUE", predecessor.finding_ref
            basis = predecessor.finding_ref
        return None, basis

    def ready_to_verify(self, assignment: VerificationAssignment, admitted: AdmittedClaim) -> bool:
        authoritative = self._admitted.get(assignment.assignment_ref, {}).get(admitted.claim_id)
        if authoritative != admitted:
            return False
        states = self._obligations[assignment.assignment_ref]
        self._refresh_current(assignment, states[admitted.claim_id])
        item = states[admitted.claim_id]
        reason, basis = self._dependency_state(assignment, item)
        if reason:
            self._transition(assignment, item.claim_id, ObligationStatus.BLOCKED, reason,
                             basis_ref=basis)
            return False
        if item.status is ObligationStatus.BLOCKED and item.reason_code.startswith("DEPENDENCY_"):
            self._transition(
                assignment, item.claim_id, ObligationStatus.OPEN,
                "DEPENDENCY_SATISFIED", basis_ref=basis,
            )
        return True

    def _active_refs(self) -> set[str]:
        return {
            record.evidence_id for record in self.runtime.ledger.active_for_case(self.case.case_id)
            if record.parser_version in self.runtime.parser_versions
        }

    def read_claims(
        self, assignment: VerificationAssignment, request: ReadRequest,
    ) -> frozenset[str]:
        pending = self._reads.get(request.request_id)
        if pending is None or pending[0] != assignment.assignment_ref:
            return frozenset()
        return frozenset(pending[2])

    def finish_read(
        self, assignment: VerificationAssignment, request: ReadRequest,
        observation: ObservationRecord, *, interpretation_failed: bool = False,
    ) -> None:
        pending = self._reads.get(request.request_id)
        if pending is None or pending[0] != assignment.assignment_ref:
            return
        if (
            observation.request_id, observation.case_id, observation.device, observation.operation
        ) != (request.request_id, request.case_id, request.device, request.operation):
            raise ContractViolation("Observation does not match the authorized read")
        del self._reads[request.request_id]
        _, key, claim_ids = pending
        if observation.status is ObservationStatus.TIMED_OUT and claim_ids:
            self._timeouts.setdefault(assignment.assignment_ref, {})[key] = claim_ids
        if interpretation_failed:
            reason = "INTERPRETATION_ERROR"
        elif issue := observation.raw_archive_error or observation.normalization_error:
            reason = issue
        elif (
            observation.status is ObservationStatus.SUCCEEDED
            or observation.has_partial_normalization
        ):
            reason = "OBSERVATION_RECORDED"
        else:
            reason = observation.error_code or observation.status.value
        status = (
            ObligationStatus.OPEN if reason == "OBSERVATION_RECORDED" else ObligationStatus.BLOCKED
        )
        for claim_id in claim_ids:
            self._transition(
                assignment, claim_id, status, reason, basis_ref=observation.observation_id,
            )

    def stop_unfinished(self, assignment: VerificationAssignment, reason: str) -> None:
        for item in self.obligations(assignment):
            if item.status in (ObligationStatus.OPEN, ObligationStatus.RUNNING):
                self._transition(assignment, item.claim_id, ObligationStatus.BLOCKED, reason)

    def planning_requirements(
        self, assignment: VerificationAssignment,
    ) -> tuple[dict[str, object], ...]:
        available = self._active_refs()
        result = []
        for item in self.obligations(assignment):
            admitted = self._admitted[assignment.assignment_ref][item.claim_id]
            plan = admitted.evidence_plan.ready_for_acquisition(available)
            can_read = (
                item.status is not ObligationStatus.DISCHARGED
                and self._dependency_state(assignment, item)[0] is None
            )
            result.append({
                "obligation_id": item.obligation_id,
                "claim": admitted.proposal.claim.model_dump(mode="json"),
                "semantic_confirmation_pending": admitted.semantic_confirmation_pending,
                "missing_needs": [need.model_dump(mode="json") for need in plan.missing_needs],
                "satisfied_need_ids": sorted(plan.satisfied_needs),
                "candidate_operations": (
                    sorted({option.operation for option in plan.query_options}) if can_read else []
                ),
                "reason": plan.unresolved_reason,
            })
        return tuple(result)

    def resource_usage(self, assignment: VerificationAssignment) -> dict[str, int]:
        lease = assignment.budget.lease_ref
        usage = self.budget.completed.get(lease, self._usage.get(lease, {})).copy()
        if local := self._access_budgets.get(lease):
            usage.update(local.used)
        return {name.value: amount for name, amount in usage.items()}

    def remaining_budget(self, assignment: VerificationAssignment) -> dict[str, int]:
        return {quota.resource.value: self._remaining(assignment, quota.resource)
                for quota in assignment.budget.quotas}

    def _remaining(self, assignment: VerificationAssignment, resource: BudgetResource) -> int:
        lease = assignment.budget.lease_ref
        reserved = self.budget.reservations.get(lease, {}).get(resource, 0)
        quota = next((q.limit for q in assignment.budget.quotas if q.resource == resource), 0)
        local = self._access_budgets.get(lease)
        if local is not None and resource in local.limits:
            return local.available(resource)
        return min(reserved, quota) - self._usage.get(lease, {}).get(resource, 0)

    def _charge(self, assignment: VerificationAssignment, resource: BudgetResource) -> None:
        self.authorize_turn(assignment)
        if self._remaining(assignment, resource) <= 0:
            raise BudgetExceeded(resource.value)
        usage = self._usage[assignment.budget.lease_ref]
        usage[resource] = usage.get(resource, 0) + 1

    def verify(
        self, assignment: VerificationAssignment, admitted: AdmittedClaim
    ) -> VerificationFinding:
        claim = admitted.proposal.claim
        if issue := self._claim_target_issue(assignment, claim):
            raise PermissionDenied(issue.code)
        if not self.ready_to_verify(assignment, admitted):
            raise PermissionDenied("OBLIGATION_NOT_READY")
        state = self._obligations[assignment.assignment_ref][admitted.claim_id]
        self._refresh_current(assignment, state)
        state = self._obligations[assignment.assignment_ref][admitted.claim_id]
        if state.finding_ref is not None and state.status is ObligationStatus.DISCHARGED:
            reused = self.runtime.committed_finding(state.finding_ref)
            if reused is not None and self._is_current_evaluation(claim, reused):
                return reused
        self._charge(assignment, BudgetResource.VERIFY_STEP)
        if state.status is ObligationStatus.INVALIDATED:
            self._transition(assignment, admitted.claim_id, ObligationStatus.OPEN, "RECHECK")
        self._transition(assignment, admitted.claim_id, ObligationStatus.RUNNING, "CHECK_STARTED")
        finding = self.runtime.verify(
            claim,
            admitted.evaluation,
            case_id=self.case.case_id,
            claim_id=admitted.claim_id,
            requirements=admitted.evidence_plan,
            parser_version=self.parser_version,
        )
        self._finding_claims[finding.finding_id] = claim.model_copy(deep=True)
        current = self._is_current_evaluation(claim, finding)
        if current and finding.assertion_truth in {TruthValue.TRUE, TruthValue.FALSE}:
            status, reason = ObligationStatus.DISCHARGED, "CURRENT_FINDING"
        elif (
            current and finding.assertion_truth is TruthValue.UNKNOWN
            and admitted.evidence_plan.query_options
            # 能力缺口（无 Checker / Checker 执行异常 / 需求规则缺失 / 语义不支持）
            # 不是"再查一次就能解决"的缺口：落 OPEN 会让协调层拿同一批查询空转，
            # 而且会把"能力缺失"重新混同为"证据不足"（SDO-P0.2 / 审计 R-01）。
            and finding.reason_code not in CAPABILITY_GAP_CODES
        ):
            status, reason = ObligationStatus.OPEN, "EVIDENCE_REQUIRED"
        else:
            status = ObligationStatus.BLOCKED
            reason = finding.reason_code or "NO_DECISIVE_FINDING"
        self._transition(
            assignment, admitted.claim_id, status, reason,
            basis_ref=finding.finding_id,
            finding_ref=finding.finding_id if status is ObligationStatus.DISCHARGED else None,
        )
        return finding

    def record_observation(
        self, observation: ObservationRecord, records: Sequence[EvidenceRecord]
    ) -> bool:
        ledger = self.runtime.ledger
        new_records = [record for record in records if ledger.get(record.evidence_id) is None]
        for record in records:
            ledger.append_once(record)
        invalidations = supersede_stale_evidence(
            ledger, case_id=self.case.case_id, new_records=new_records,
            source=f"observation:{observation.observation_id}",
            recorded_at=observation.collected_at,
            observation=observation,
        )
        derivation = relations_from_observation_evidence(observation, records)
        self._relations.update(
            (relation.relation_id, relation) for relation in derivation.relations
        )
        return bool(new_records or invalidations)

    @property
    def relations(self) -> tuple[NetworkRelation, ...]:
        """Relation records staged for the Case's normal NetworkContext commit."""
        return tuple(self._relations.values())

    def claim_for_finding(self, finding_id: str) -> AtomicClaim | None:
        """读取已完成验证对应的规范化命题，供上下文投影使用。"""
        claim = self._finding_claims.get(finding_id)
        return None if claim is None else claim.model_copy(deep=True)

    def annotate_finding(self, finding: VerificationFinding) -> VerificationFinding:
        r"""P2-3：把取证失败的结构化原因持久化进已提交的 UNKNOWN Finding。

        `Finding` 一旦入库便是不可变、内容寻址的身份；本方法是对已验证真值结果的
        一个**诊断注解**通道：保持 `finding_id` 不变、真值仍为 `UNKNOWN`，
        只在 `unresolved_reason` 上追加 ``ACQUISITION_FAILED[<status>]: <error_code>``。
        归口的动机是让下游（诊断上下文投影 → L4）通过 store 读取时也能看到
        “为什么没拿到证据”，而不是把“无证据”误当成“命题为假”。

        安全边界由调用方（验证智能体）保证：只对被准入 Claim 的 UNKNOWN Finding
        注解、每条 Claim 只注解一次；本方法自身不新建、不删除任何 Finding。
        """
        return self.runtime.annotate_finding(finding)

    def _claim_target_issue(
        self, assignment: VerificationAssignment, claim: AtomicClaim,
    ) -> AdmissionIssue | None:
        return claim_target_issue(
            claim, _investigation_target(claim), self.case, assignment, self.active_scope,
            self.evaluation_for(claim), self.runtime.ledger.active_for_case(self.case.case_id),
            self.runtime.parser_versions,
        )

    @staticmethod
    def _read_attempt_key(
        option: EvidenceQueryOption, evaluation: EvaluationContext | None,
    ) -> ReadAttemptKey:
        config = evaluation.config_epoch if evaluation is not None else None
        state = (
            evaluation.state_epoch
            if evaluation is not None and option.operation != READ_DEVICE_CONFIG
            else None
        )
        return read_option_key(option), config, state

    def discover_binding(
        self, assignment: VerificationAssignment, action: DiscoverBindingAction,
    ) -> tuple[ReadRequest | None, str | None]:
        self.authorize_turn(assignment)
        option = policy_binding_discovery(assignment).get(action.token)
        if option is None:
            option = self._discovery_reads.get(action.token)
        target = _option_target(option) if option is not None else None
        if option is None or target is None or not (
            assignment.granted_scope.contains_exact_target(target)
            and self.active_scope.admits(target)
        ):
            return None, "DISCOVERY_UNAVAILABLE"
        if issue := _option_issue(
            option, target, self.case, assignment, self.permissions, self.runtime.resolver,
        ):
            return None, issue.code
        request, reason = self._schedule_read(assignment, [(option, target, None)], {})
        return request, "DISCOVERY_UNAVAILABLE" if reason == "NO_ELIGIBLE_NEXT_READ" else reason

    def request_retries(
        self, assignment: VerificationAssignment, action: RetryObligationAction,
    ) -> tuple[frozenset[str], tuple[AdmissionIssue, ...]]:
        self.authorize_turn(assignment)
        task = assignment.assignment_ref
        states = {
            item.obligation_id: item for item in self.obligations(assignment)
            if item.status is not ObligationStatus.DISCHARGED
        }
        timeouts = self._timeouts.get(task, {})
        retries = self._retried.get(task, ())
        requested = self._retry_requested.setdefault(task, {})
        accepted = set()
        for ref in action.obligation_refs:
            state = states.get(ref)
            if state is None:
                continue
            item = self._admitted[task][state.claim_id]
            for option in item.evidence_plan.query_options:
                key = self._read_attempt_key(option, self.evaluation_for(item.proposal.claim))
                if key not in retries and state.claim_id in timeouts.get(key, ()):
                    requested.setdefault(key, set()).add(ref)
                    accepted.add(ref)
        rejected = tuple(
            AdmissionIssue("RETRY_NOT_ELIGIBLE", f"No retryable timeout for {ref}.")
            for ref in dict.fromkeys(action.obligation_refs) if ref not in accepted
        )
        return frozenset(accepted), rejected

    def next_authorized_read(
        self,
        assignment: VerificationAssignment,
        admitted: tuple[AdmittedClaim, ...],
        *,
        retry_refs: frozenset[str] | None = None,
    ) -> tuple[ReadRequest | None, str | None]:
        self.authorize_turn(assignment)
        active = self._active_refs()
        states = {item.claim_id: item for item in self.obligations(assignment)}
        options: list[tuple[EvidenceQueryOption, InvestigationTarget | None, str | None]] = [
            (option, _investigation_target(item.proposal.claim), item.claim_id)
            for item in admitted
            if (retry_refs is None or states[item.claim_id].obligation_id in retry_refs)
            and self.ready_to_verify(assignment, item)
            and states[item.claim_id].status is not ObligationStatus.DISCHARGED
            and self._claim_target_issue(assignment, item.proposal.claim) is None
            for option in item.evidence_plan.ready_for_acquisition(active).query_options
        ]
        return self._schedule_read(assignment, options, states, retry_only=retry_refs is not None)

    def _schedule_read(
        self,
        assignment: VerificationAssignment,
        options: list[tuple[EvidenceQueryOption, InvestigationTarget | None, str | None]],
        states: Mapping[str, VerificationObligation],
        *,
        retry_only: bool = False,
    ) -> tuple[ReadRequest | None, str | None]:
        task = assignment.assignment_ref
        retries = self._retried.setdefault(task, set())
        seen = self._attempted.setdefault(task, set())
        timeouts = self._timeouts.get(task, {})
        requested = self._retry_requested.get(task, {})
        bound_options: list[tuple[EvidenceQueryOption, InvestigationTarget | None, str | None]] = []
        for option, target, claim_id in options:
            bound = bind_unique_afi(ReadRequest(
                request_id="admission-preview",
                case_id=self.case.case_id,
                device=option.device,
                operation=option.operation,
                scope=option.scope,
                args=option.args,
            ))
            if bound.scope != option.scope:
                option = option.model_copy(update={"scope": bound.scope})
            bound_options.append((option, target, claim_id))
        options = bound_options
        repeated = False
        needs_verification_budget = False
        for option, target, claim_id in options:
            requires_verification = claim_id is not None
            if target is None or _option_issue(
                option, target, self.case, assignment, self.permissions, self.runtime.resolver
            ):
                continue
            capability = self.runtime.resolver.capabilities.get(option.operation)
            if (
                requires_verification
                and capability.parser_version not in self.runtime.parser_versions
            ):
                continue
            key = self._read_attempt_key(
                option, states[claim_id].evaluation if claim_id is not None else None,
            )
            eligible_retry = (
                claim_id is not None and key not in retries and claim_id in timeouts.get(key, ())
                and states[claim_id].obligation_id in requested.get(key, ())
            )
            if retry_only and not eligible_retry:
                continue
            previously_discovered = (key[0], None, None) in seen
            already_read = key in seen or previously_discovered or (
                not requires_verification and any(prior[0] == key[0] for prior in seen)
            )
            if already_read and not eligible_retry:
                repeated = True
                continue
            if (
                requires_verification
                and self._remaining(assignment, BudgetResource.VERIFY_STEP) <= 0
            ):
                needs_verification_budget = True
                continue
            request = ReadRequest(
                request_id=f"{assignment.assignment_ref}:{uuid4()}",
                case_id=self.case.case_id,
                device=option.device,
                operation=option.operation,
                scope=option.scope,
                args=option.args,
                # P4 任务维度：授权的只读请求一律标注它服务的验证任务（assignment_ref /
                # Goal 身份），网关以此为结构性溯源元数据转发进观测记录。
                task_ref=assignment.goal.goal_id,
            )
            self._charge(assignment, BudgetResource.NETWORK_READ)
            if eligible_retry:
                retries.add(key)
                requested.pop(key, None)
            seen.add(key)
            served = tuple(dict.fromkeys(
                served_claim for candidate, candidate_target, served_claim in options
                if served_claim is not None
                and self._read_attempt_key(candidate, states[served_claim].evaluation) == key
                and candidate_target is not None
                and _option_issue(candidate, candidate_target, self.case, assignment,
                                  self.permissions, self.runtime.resolver) is None
            )) if requires_verification else ()
            self._reads[request.request_id] = (task, key, served)
            for served_claim in served:
                self._transition(
                    assignment, served_claim, ObligationStatus.RUNNING,
                    "RETRY_STARTED" if eligible_retry else "ACQUISITION_STARTED",
                    basis_ref=request.request_id,
                )
            return request, None
        if needs_verification_budget:
            raise BudgetExceeded(BudgetResource.VERIFY_STEP.value)
        if repeated:
            return None, "REPEATED_READ"
        return None, "NO_ELIGIBLE_RETRY" if retry_only else "NO_ELIGIBLE_NEXT_READ"

    def required_claim_ids(self, assignment: VerificationAssignment) -> frozenset[str]:
        r"""本 Goal 目前已知的必需 Claim 身份集合（`DECISIVE` 的那些）。"""
        return frozenset(
            item.claim_id for item in self.obligations(assignment) if item.role == "DECISIVE"
        )

    def required_claims_address_question(self, assignment: VerificationAssignment, ref: str) -> bool:
        required = self.required_claim_ids(assignment)
        admitted = self._admitted.get(assignment.assignment_ref, {})
        return bool(required) and all(
            ref in admitted[claim_id].proposal.addresses_refs for claim_id in required
        )

    def goal_answered(
        self, assignment: VerificationAssignment, findings: tuple[VerificationFinding, ...]
    ) -> bool:
        r"""Goal 是否已回答：判据见 `goal_is_answered()`。

        旧实现是 `bool(items)`：只要有任何一条 Finding 取得 TRUE/FALSE 就宣布 Goal
        已回答。多 Claim Goal 因此会在第一条命题出结果时提前结束，剩下的关键命题
        再也不会被检查——报告看起来是 `ANSWERED`，实际只回答了一部分。
        """
        self._check(assignment)
        analysis = self.goal_analysis(assignment)
        if assignment.goal.causal_scope is not None or (analysis and analysis.causal_scope):
            return False
        candidates = tuple(
            (claim, finding) for finding in findings
            if (claim := self._finding_claims.get(finding.finding_id)) is not None
        )
        required = self.required_claim_ids(assignment)
        discharged = {item.claim_id for item in self.obligations(assignment)
                      if item.status is ObligationStatus.DISCHARGED}
        return required <= discharged and goal_is_answered(
            required, self.current_findings(assignment, candidates),
        )

    def scoped_findings(
        self, assignment: VerificationAssignment,
        candidates: Iterable[tuple[AtomicClaim, VerificationFinding]],
    ) -> tuple[tuple[AtomicClaim, VerificationFinding], ...]:
        """Attenuate externally validated findings to the current grant."""
        return tuple(
            (claim, finding) for claim, finding in candidates
            if self._claim_target_issue(assignment, claim) is None
        )

    def current_findings(
        self,
        assignment: VerificationAssignment,
        candidates: tuple[tuple[AtomicClaim, VerificationFinding], ...],
    ) -> tuple[VerificationFinding, ...]:
        """Exclude superseded evidence, scope and evaluation context from goal decisions."""
        return tuple(
            finding for claim, finding in candidates
            if assignment.assignment_ref not in self.revoked
            and self._claim_target_issue(assignment, claim) is None
            and self._is_current_evaluation(claim, finding)
            and (
                (obligation := self._obligations.get(assignment.assignment_ref, {}).get(
                    finding.claim_id,
                )) is None
                or self._dependency_state(assignment, obligation)[0] is None
            )
        )

    def _is_current_evaluation(self, claim: AtomicClaim, finding: VerificationFinding) -> bool:
        evaluation = finding.evaluation
        subject, spec, args = self.runtime.resolver.validate_claim(claim)
        if (
            not self.runtime.is_committed(finding)
            or stable_claim_id(self.case.case_id, claim) != finding.claim_id
            or finding.checker_id != spec.checker_id
            or finding.checker_implementation_version != spec.checker_version
            or spec.checker_id not in self.runtime.checker_ids
            or assertion_truth(finding.predicate_truth, claim.polarity)
            is not finding.assertion_truth
        ):
            return False
        records, invalid = self.runtime.prepare_evidence(
            subject, args, evaluation, case_id=self.case.case_id,
        )
        eligible = {record.evidence_id for record in records}
        if not set(finding.evidence_refs) <= eligible:
            return False
        if finding.assertion_truth is not TruthValue.UNKNOWN and (
            eligible | invalid.keys() != set(finding.evidence_refs + finding.excluded_evidence_refs)
            or invalid != {
                ref: code for ref, code in finding.evidence_reasons.items()
                if code.startswith("LEDGER.")
            }
        ):
            return False
        base = self.evaluation_for(claim)
        if spec.semantic_model is None:
            return evaluation == base
        if not isinstance(subject, RoutingPolicyIdentity):
            return False
        if base != evaluation.model_copy(update={
            "semantics_profile_id": None, "semantics_profile_digest": None
        }):
            return False
        if evaluation.semantics_profile_id is None or evaluation.semantics_profile_digest is None:
            return finding.assertion_truth is TruthValue.UNKNOWN and evaluation == base
        resolution = resolve_policy_profile(
            self.runtime.profiles, spec, subject, evaluation,
            records,
            case_id=self.case.case_id,
            parsers=self.runtime.parser_versions if self.parser_version is None
            else self.runtime.parser_versions & {self.parser_version},
        )
        return resolution.profile is not None or (
            finding.assertion_truth is TruthValue.UNKNOWN
            and finding.reason_code == resolution.reason_code
        )

    def receive_report(self, report: VerificationReport) -> VerificationReport:
        assignment = self._assignments.get(report.assignment_ref)
        if assignment is None:
            raise PermissionDenied("ASSIGNMENT_NOT_FOUND")
        previous = self.reports.get(report.assignment_ref)
        replay = previous == report
        if (
            (report.assignment_ref, report.goal_id, report.case_id)
            != (assignment.assignment_ref, assignment.goal.goal_id, self.case.case_id)
            or report.obligations != self.obligations(assignment)
            or report.accepted_assessments != self.assessments(assignment)
            or report.span_refs != self.report_spans(assignment)
            or (not replay and report.current_assessment_refs != tuple(
                row.assessment_id for row in self.current_assessments(assignment)
            ))
            or any(ref not in self._finding_claims for ref in report.finding_refs)
            or not set(report.current_finding_refs) <= set(report.finding_refs)
            or (report.agent_assessment is not None and not replay)
            or ((report.goal_analysis is not None or report.goal_analysis_history) and not replay)
        ):
            raise PermissionDenied("VERIFICATION_REPORT_MISMATCH")
        if report.status is GoalResolutionStatus.ANSWERED:
            findings = tuple(
                finding for ref in report.current_finding_refs
                if (finding := self.runtime.committed_finding(ref)) is not None
            )
            if not self.goal_answered(assignment, findings):
                raise PermissionDenied("UNGROUNDED_GOAL_ANSWER")
        if replay:
            return report.model_copy(deep=True)
        aggregate = self.assessment_projection(assignment)
        investigation = report.investigation
        if investigation is not None and aggregate is not None:
            investigation = investigation.model_copy(update={
                "gap_codes": aggregate.reason_codes,
                "assessment_stop": finish_assessment(
                    aggregate, investigation.assessment_stop, report.stop_reason,
                ),
                "resource_usage": self.resource_usage(assignment),
            })
        direct_answer = next((
            row.proposal.explanation for row in reversed(report.accepted_assessments)
            if row.direct_goal_answer and aggregate is not None
            and row.assessment_id in aggregate.basis_assessment_refs
        ), None)
        applicable = set(aggregate.applicable_assessment_refs) if aggregate else set()
        finding_evidence = {
            ref for identity in report.finding_refs
            if (finding := self.runtime.committed_finding(identity)) is not None
            for ref in finding.evidence_refs
        }
        assessment_evidence = {
            ref for row in report.accepted_assessments if row.assessment_id in applicable
            for ref in row.proposal.evidence_refs
        }
        result = report.model_copy(
            update={
                "goal_question": assignment.goal.question,
                "evidence_refs": tuple(sorted(finding_evidence | assessment_evidence)),
                "goal_analysis": self.goal_analysis(assignment),
                "goal_analysis_history": self.goal_analysis_history(assignment),
                "current_assessment_refs": tuple(
                    ref for ref in report.current_assessment_refs
                    if ref in applicable
                ),
                "agent_assessment": aggregate, "investigation": investigation,
                "answer": direct_answer or report.answer,
            },
            deep=True,
        )
        self.reports[report.assignment_ref] = result.model_copy(deep=True)
        return result
