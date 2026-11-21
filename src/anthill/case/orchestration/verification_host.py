"""In-process Host orchestration for a single Case's verification assignments."""

import json
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Protocol
from uuid import uuid4

from anthill.case.budget import BudgetLedger
from anthill.case.orchestration.verification_admission import (
    AdmittedClaim,
    PlanAdmissionResult,
    _authorized_option,
    _check_assignment,
    _investigation_target,
    _option_target,
    admit_verification_plan,
)
from anthill.case.policies.permissions import ReadPermissionPolicy
from anthill.contracts.case import CaseRecord
from anthill.contracts.claims import AtomicClaim
from anthill.contracts.enums import BudgetResource, TruthValue
from anthill.contracts.errors import BudgetExceeded, PermissionDenied
from anthill.contracts.evidence import EvaluationContext
from anthill.contracts.findings import VerificationFinding
from anthill.contracts.goals import (
    VerificationAssignment,
    VerificationGoal,
    VerificationPlanProposal,
    VerificationReport,
)
from anthill.contracts.network import ReadRequest
from anthill.contracts.scopes import InvestigationScope, InvestigationTarget
from anthill.verification.checkers.runtime import VerificationRuntime
from anthill.verification.requirements import EvidenceQueryOption
from anthill.verification.semantics import SemanticsProfile


class _VerificationRunner(Protocol):
    async def run(self, assignment: VerificationAssignment) -> VerificationReport: ...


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
        goal_criterion: Callable[[VerificationGoal, tuple[VerificationFinding, ...]], bool]
        | None = None,
        discovery_reads: Mapping[str, EvidenceQueryOption] | None = None,
        profiles: Mapping[str, SemanticsProfile] | None = None,
        parser_version: str | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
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
        self.goal_criterion = goal_criterion
        self._discovery_reads = {
            key: option.model_copy(deep=True) for key, option in (discovery_reads or {}).items()
        }
        self.profiles = dict(profiles or {})
        if parser_version is not None and parser_version not in runtime.parser_versions:
            raise ValueError("Host parser version must be approved by the runtime")
        self.parser_version = parser_version
        self.now = now
        self._usage: dict[str, dict[BudgetResource, int]] = {}
        self.reports: dict[str, VerificationReport] = {}
        self._finding_claims: dict[str, AtomicClaim] = {}

    async def delegate(self, assignment_ref: str, agent: _VerificationRunner) -> VerificationReport:
        assignment = self._assignments.get(assignment_ref)
        if assignment is None:
            raise PermissionDenied("ASSIGNMENT_NOT_FOUND")
        self._check(assignment)
        return await agent.run(assignment.model_copy(deep=True))

    def _check(self, assignment: VerificationAssignment) -> None:
        authoritative = self._assignments.get(assignment.assignment_ref)
        issue = _check_assignment(
            assignment.assignment_ref,
            authoritative,
            self.revoked,
            self.case,
            self.active_scope,
            assignment.goal.goal_id,
            self.diagnosis_revision,
            self.now(),
        )
        if issue is not None:
            raise PermissionDenied(issue.code)
        if authoritative != assignment:
            raise PermissionDenied("ASSIGNMENT_MISMATCH")

    def begin(self, assignment: VerificationAssignment) -> None:
        self._check(assignment)
        lease = assignment.budget.lease_ref
        if lease in self._usage or lease not in self.budget.reservations:
            raise PermissionDenied("ASSIGNMENT_LEASE_UNAVAILABLE")
        self._usage[lease] = {}

    def close(self, assignment: VerificationAssignment) -> None:
        lease = assignment.budget.lease_ref
        usage = self._usage[lease]
        self.budget.commit(lease, usage)
        del self._usage[lease]

    def remaining_seconds(self, assignment: VerificationAssignment) -> float:
        self._check(assignment)
        deadline = min(
            assignment.expires_at,
            assignment.budget.deadline_at,
            assignment.issued_at + timedelta(seconds=assignment.budget.wall_time_seconds),
        )
        return max(0.0, (deadline - self.now()).total_seconds())

    def admit(
        self, assignment: VerificationAssignment, proposal: VerificationPlanProposal
    ) -> PlanAdmissionResult:
        self._check(assignment)
        return admit_verification_plan(
            proposal,
            assignment_ref=assignment.assignment_ref,
            assignments=self._assignments,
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
            profiles=self.profiles,
            available_evidence=(
                record
                for record in self.runtime.ledger.active_for_case(self.case.case_id)
                if record.parser_version in self.runtime.parser_versions
            ),
            lease_usage=self._usage[assignment.budget.lease_ref],
        )

    def _remaining(self, assignment: VerificationAssignment, resource: BudgetResource) -> int:
        lease = assignment.budget.lease_ref
        reserved = self.budget.reservations.get(lease, {}).get(resource, 0)
        quota = next((q.limit for q in assignment.budget.quotas if q.resource == resource), 0)
        return min(reserved, quota) - self._usage[lease].get(resource, 0)

    def _charge(self, assignment: VerificationAssignment, resource: BudgetResource) -> None:
        self._check(assignment)
        if self._remaining(assignment, resource) <= 0:
            raise BudgetExceeded(resource.value)
        usage = self._usage[assignment.budget.lease_ref]
        usage[resource] = usage.get(resource, 0) + 1

    def verify(
        self, assignment: VerificationAssignment, admitted: AdmittedClaim
    ) -> VerificationFinding:
        claim = admitted.proposal.claim
        target = _investigation_target(claim)
        if not self._target_allowed(assignment, target):
            raise PermissionDenied("OUT_OF_GRANTED_SCOPE")
        self._charge(assignment, BudgetResource.VERIFY_STEP)
        _, spec, _ = self.runtime.resolver.validate_claim(claim)
        finding = self.runtime.verify(
            claim,
            admitted.evaluation,
            case_id=self.case.case_id,
            claim_id=admitted.claim_id,
            requirements=admitted.evidence_plan,
            profile=self.profiles.get(spec.checker_id),
            parser_version=self.parser_version,
        )
        self._finding_claims[finding.finding_id] = claim.model_copy(deep=True)
        return finding

    def claim_for_finding(self, finding_id: str) -> AtomicClaim | None:
        """读取已完成验证对应的规范化命题，供上下文投影使用。"""
        claim = self._finding_claims.get(finding_id)
        return None if claim is None else claim.model_copy(deep=True)

    def _target_allowed(
        self, assignment: VerificationAssignment, target: InvestigationTarget | None
    ) -> bool:
        return (
            target is not None
            and assignment.granted_scope.contains_exact_target(target)
            and self.active_scope.admits(target)
            and target.device in self.case.task.readable_devices
            and target.device not in self.case.task.denied_read_devices
        )

    def next_authorized_read(
        self,
        assignment: VerificationAssignment,
        admitted: tuple[AdmittedClaim, ...],
        discovery_intent: str | None,
        attempted: set[str],
    ) -> tuple[ReadRequest | None, str | None]:
        self._check(assignment)
        options = [
            (option, _investigation_target(item.proposal.claim), True)
            for item in admitted
            for option in item.evidence_plan.query_options
        ]
        discovery = self._discovery_reads.get(discovery_intent) if discovery_intent else None
        if discovery is not None:
            options.append((discovery, _option_target(discovery), False))

        repeated = False
        needs_verification_budget = False
        for option, target, requires_verification in options:
            if target is None or not self._target_allowed(assignment, target):
                continue
            if not _authorized_option(
                option, target, self.case, assignment, self.permissions, self.runtime.resolver
            ):
                continue
            capability = self.runtime.resolver.capabilities.get(option.operation)
            if (
                requires_verification
                and capability.parser_version not in self.runtime.parser_versions
            ):
                continue
            key = json.dumps(
                [option.operation, option.device, option.scope.model_dump(), option.args],
                sort_keys=True,
                separators=(",", ":"),
            )
            if key in attempted:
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
            )
            self._charge(assignment, BudgetResource.NETWORK_READ)
            attempted.add(key)
            return request, None
        if needs_verification_budget:
            raise BudgetExceeded(BudgetResource.VERIFY_STEP.value)
        if repeated:
            return None, "REPEATED_READ"
        return None, "DISCOVERY_UNAVAILABLE" if discovery_intent else "NO_ELIGIBLE_NEXT_READ"

    def goal_answered(
        self, assignment: VerificationAssignment, findings: tuple[VerificationFinding, ...]
    ) -> bool:
        self._check(assignment)
        return (
            self.goal_criterion is not None
            and any(
                item.assertion_truth in {TruthValue.TRUE, TruthValue.FALSE} for item in findings
            )
            and self.goal_criterion(
                assignment.goal.model_copy(deep=True),
                tuple(item.model_copy(deep=True) for item in findings),
            )
        )

    def current_findings(
        self,
        assignment: VerificationAssignment,
        candidates: tuple[tuple[AtomicClaim, VerificationFinding], ...],
    ) -> tuple[VerificationFinding, ...]:
        """Exclude superseded evidence, scope and evaluation context from goal decisions."""
        active_refs = {
            record.evidence_id for record in self.runtime.ledger.active_for_case(self.case.case_id)
        }
        return tuple(
            finding
            for claim, finding in candidates
            if self._target_allowed(assignment, _investigation_target(claim))
            and finding.evaluation == self.evaluation_for(claim)
            and active_refs.issuperset(finding.evidence_refs)
        )

    def receive_report(self, report: VerificationReport) -> None:
        self.reports[report.assignment_ref] = report.model_copy(deep=True)
