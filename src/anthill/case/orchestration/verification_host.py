"""In-process Host orchestration for a single Case's verification assignments."""

from collections.abc import Callable, Collection, Iterable, Mapping
from datetime import UTC, datetime, timedelta

from anthill.case.budget import BudgetLedger, protected_resources, set_protected_resources
from anthill.case.orchestration.diagnosis_read import bind_unique_afi
from anthill.case.orchestration.verification_admission import (
    _check_assignment,
    observation_grant_target,
    observation_target,
)
from anthill.case.policies.permissions import ReadPermissionPolicy
from anthill.contracts.case import CaseRecord
from anthill.contracts.enums import BudgetResource
from anthill.contracts.errors import (
    BudgetExceeded,
    ContractViolation,
    PermissionDenied,
    UnsupportedCapability,
)
from anthill.contracts.goals import (
    VerificationAssignment,
    VerificationReport,
)
from anthill.contracts.network import READ_CLI, ReadRequest, ReadScope
from anthill.contracts.scopes import InvestigationScope, InvestigationTarget
from anthill.network.capabilities import READ_DEVICE_CONFIG, CapabilityRegistry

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
        capabilities: CapabilityRegistry,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        protected_lease: Mapping[BudgetResource, int] | None = None,
    ) -> None:
        self.case = case
        self.active_scope = active_scope
        self.diagnosis_revision = diagnosis_revision
        self._assignments = {key: item.model_copy(deep=True) for key, item in assignments.items()}
        self.revoked: set[str] = set()
        self.budget = budget
        self.permissions = permissions
        self.capabilities = capabilities
        self._added_targets: dict[str, tuple[InvestigationTarget, ...]] = {}
        self.now = now
        self._protected_lease = dict(protected_lease or {})
        self._access_budgets: dict[str, BudgetLedger] = {}
        self._report_spans: dict[str, set[str]] = {}
        self._usage: dict[str, dict[BudgetResource, int]] = {}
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
            raise PermissionDenied(issue)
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
        lease = assignment.budget.lease_ref
        if lease not in self._usage:
            return
        usage = self._usage[lease]
        if (local := self._access_budgets.pop(lease, None)) is not None:
            usage.update(local.used)
        if lease in self.budget.reservations or any(usage.values()):
            self.budget.commit(lease, usage)
        del self._usage[lease]
        self._return_protection(usage)

    def cancel_unstarted(self, assignment: VerificationAssignment) -> None:
        self.budget.release(assignment.budget.lease_ref)
        self._return_protection({})

    def _return_protection(self, used: Mapping[BudgetResource, int]) -> None:
        unused = {resource: amount - used.get(resource, 0)
                  for resource, amount in self._protected_lease.items() if amount > used.get(resource, 0)}
        if unused:
            reserve = protected_resources(self.budget, "verification")
            for resource, amount in unused.items():
                reserve[resource] = reserve.get(resource, 0) + amount
            set_protected_resources(self.budget, "verification", reserve)
        self._protected_lease.clear()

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

    def investigation_targets(self, assignment: VerificationAssignment) -> tuple[InvestigationTarget, ...]:
        return (*assignment.granted_scope.targets, *self._added_targets.get(assignment.assignment_ref, ()))

    def investigation_scope(self, assignment: VerificationAssignment) -> InvestigationScope:
        targets = self.investigation_targets(assignment)
        return assignment.granted_scope.model_copy(update={
            "targets": targets, "observation_targets": frozenset(target.device for target in targets),
        })

    def can_expand(self, assignment: VerificationAssignment) -> bool:
        scope = self.investigation_scope(assignment)
        return self._remaining(assignment, BudgetResource.SCOPE_PIVOT) > 0 and any(
            self.case.task.can_read(device) for device in self.active_scope.observation_targets - scope.devices
        )

    def expand_scope(
        self, assignment: VerificationAssignment, devices: Collection[str],
        persist: Callable[[tuple[InvestigationTarget, ...], int], None],
    ) -> tuple[str, ...]:
        self.authorize_turn(assignment)
        current = self.investigation_scope(assignment)
        requested = frozenset(device.upper() for device in devices)
        if any(not self.case.task.can_read(device) or not self.active_scope.observes(device) for device in requested):
            raise PermissionDenied("VERIFICATION_SCOPE_OUTSIDE_PARENT")
        new_devices = requested - current.devices
        if not new_devices:
            return ()
        added = tuple(target for target in self.active_scope.targets if target.device in new_devices)
        if not self.active_scope.targets:
            added = tuple(InvestigationTarget(device=device) for device in sorted(new_devices))
        if {target.device for target in added} != new_devices:
            raise PermissionDenied("VERIFICATION_SCOPE_OUTSIDE_PARENT")
        self._charge(assignment, BudgetResource.SCOPE_PIVOT)
        prior = self._added_targets.get(assignment.assignment_ref, ())
        try:
            persist(added, len(prior) + len(added))
        except BaseException:
            self._usage[assignment.budget.lease_ref][BudgetResource.SCOPE_PIVOT] -= 1
            raise
        self._added_targets[assignment.assignment_ref] = (*prior, *added)
        return tuple(sorted(new_devices))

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
        target = observation_target(request)
        if (
            request.operation == READ_DEVICE_CONFIG and target is not None
            and request.args == {"section": "bgp"}
            and (request.device in assignment.normalized_config_devices
                 or target in self.investigation_targets(assignment))
        ):
            return self.active_scope.observes(request.device)
        if target is None or not self.active_scope.observes(target.device):
            return False
        device_target = InvestigationTarget(device=target.device)
        if (
            device_target in self.investigation_targets(assignment)
            and self.active_scope.admits(device_target)
        ):
            return True
        return any(
            observation_grant_target(request.operation, granted).matches_exactly(target)
            for granted in self.investigation_targets(assignment)
        ) and (
            not self.active_scope.targets or any(
                observation_grant_target(request.operation, granted).matches_exactly(target)
                for granted in self.active_scope.targets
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
        registry = self.capabilities
        for operation in sorted(assignment.observation_operations):
            if operation == READ_CLI and admit_cli is not None:
                options = []
                for device in sorted(self.investigation_scope(assignment).devices):
                    if InvestigationTarget(device=device) not in self.investigation_targets(assignment):
                        continue
                    commands = cli_candidates(device)
                    for command in dict.fromkeys(commands):
                        request = ReadRequest(
                            case_id=self.case.case_id, request_id="projection",
                            device=device, operation=READ_CLI, args={"command": command},
                        )
                        try:
                            request, _ = admit_cli(request)
                        except (PermissionDenied, ContractViolation, UnsupportedCapability):
                            continue
                        if self.permits_observation(assignment, request):
                            options.append({
                                "device": device, "scope": {}, "args": request.args,
                                "binding": "DEVICE_SCOPE",
                            })
                if options:
                    result[operation] = options
                continue
            targets = self.investigation_targets(assignment)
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
        if request.task_ref != assignment.assignment_ref or not self.permits_observation(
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
        return tuple(sorted(self._report_spans.get(assignment.assignment_ref, ())))


    def revise_scope(
        self, scope: InvestigationScope,
    ) -> None:
        """Retire grants superseded by a Host-approved scope revision."""
        if scope.case_id != self.case.case_id or scope.revision <= self.active_scope.revision:
            raise PermissionDenied("INVALID_SCOPE_REVISION")
        self.active_scope = scope
        self.revoked.update(self._assignments)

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


    def receive_report(self, report: VerificationReport) -> VerificationReport:
        from anthill.case.orchestration.report_admission import matches_assignment

        assignment = self._assignments.get(report.assignment_ref)
        if assignment is None:
            raise PermissionDenied("ASSIGNMENT_NOT_FOUND")
        if (
            report.case_id != self.case.case_id or report.goal_id != assignment.goal.goal_id
            or (report.report_ref is not None and not matches_assignment(report, assignment))
            or (report.report_ref is None and report.agent_reported)
        ):
            raise PermissionDenied("VERIFICATION_REPORT_MISMATCH")
        if report.report_ref is not None:
            return report
        return report.model_copy(update={"goal_question": assignment.goal.proposition})
