"""In-process Host orchestration for a single Case's verification assignments."""

from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from uuid import uuid4
from datetime import UTC, datetime, timedelta

from anthill.communication.messages import VerificationRequestPayload
from anthill.host.budget import ACCESS_RESOURCES, BudgetLedger, protected_resources, set_protected_resources
from anthill.host.grants import _check_assignment, issue_verification_assignment
from anthill.host.scope import grant_exact_targets
from anthill.network.selectors import bind_unique_afi, observation_grant_target, observation_target
from anthill.host.permissions import ReadPermissionPolicy
from anthill.contracts.case import CaseRecord
from anthill.contracts.enums import BudgetResource
from anthill.contracts.errors import (
    BudgetExceeded,
    ContractViolation,
    PermissionDenied,
    UnsupportedCapability,
)
from anthill.contracts.verification import VerificationAssignment
from anthill.communication.messages import VerificationReport
from anthill.contracts.network import READ_CLI, ReadRequest, ReadScope
from anthill.contracts.scopes import InvestigationScope, InvestigationTarget
from anthill.network.capabilities import READ_DEVICE_CONFIG, CapabilityRegistry

def preview_verification_delivery(
    payload: dict, *, assignment_remaining: Mapping, case_remaining: Mapping, first_bytes: int,
) -> None:
    """Preview one actual debit against each balance, never replace a Case cap with a lease cap."""
    for view, balances in (
        (payload["progress"]["remaining_budget"], assignment_remaining),
        (payload.get("remaining_case_resources", {}), case_remaining),
    ):
        for key in (BudgetResource.MODEL_RAW_BYTES.value, BudgetResource.ARCHIVE_SCAN_BYTES.value):
            if key not in view or key not in balances:
                continue
            remaining = balances[key]
            if key == BudgetResource.MODEL_RAW_BYTES.value and remaining is not None:
                remaining = max(0, remaining - first_bytes)
            view[key] = remaining


class VerificationHost:
    def __init__(
        self,
        *,
        case: CaseRecord,
        active_scope: InvestigationScope,
        diagnosis_revision: int,
        request: VerificationRequestPayload,
        assignments: Mapping[str, VerificationAssignment],
        budget: BudgetLedger,
        permissions: ReadPermissionPolicy,
        capabilities: CapabilityRegistry,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        protected_lease: Mapping[BudgetResource, int] | None = None,
    ) -> None:
        self.request = request
        self.case = case
        self.active_scope = active_scope
        self.diagnosis_revision = diagnosis_revision
        self._assignments = {key: item.model_copy(deep=True) for key, item in assignments.items()}
        self.revoked: set[str] = set()
        self.budget = budget
        self.permissions = permissions
        self.capabilities = capabilities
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
        if self.request.request_ref != assignment.request_ref:
            raise PermissionDenied("REQUEST_MISMATCH")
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
                 or target in assignment.granted_scope.targets)
        ):
            return self.active_scope.observes(request.device)
        if target is None or not self.active_scope.observes(target.device):
            return False
        device_target = InvestigationTarget(device=target.device)
        if (
            device_target in assignment.granted_scope.targets
            and self.active_scope.admits(device_target)
        ):
            return True
        return any(
            observation_grant_target(request.operation, granted).matches_exactly(target)
            for granted in assignment.granted_scope.targets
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
                for device in sorted(assignment.granted_scope.devices):
                    if InvestigationTarget(device=device) not in assignment.granted_scope.targets:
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
                            options.append({"device": device})
                            break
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
        if request.task_ref != assignment.assignment_ref or not self.permits_observation(
            assignment, request,
        ):
            raise PermissionDenied("OBSERVATION_OUTSIDE_ASSIGNMENT")
        resource = BudgetResource.NETWORK_READ
        if self._remaining(assignment, resource) == 0:
            case_limit = self.budget.limits.get(resource, 0)
            case_exhausted = case_limit is not None and (
                case_limit <= self.budget.used.get(resource, 0)
                + self._usage[assignment.budget.lease_ref].get(resource, 0)
            )
            reason = (
                "NETWORK_READ_CASE_EXHAUSTED" if case_exhausted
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

    def remaining_budget(
        self, assignment: VerificationAssignment, *, role_limit: Callable[[str], int | None] | None = None,
    ) -> dict[str, int | None]:
        remaining = {quota.resource.value: self._remaining(assignment, quota.resource)
                     for quota in assignment.budget.quotas}
        if role_limit is not None and (limit := role_limit("diagnosis.verifier")) is not None:
            calls = BudgetResource.LLM_CALL.value
            local = remaining.get(calls, 0)
            remaining[calls] = limit if local is None else min(local, limit)
        return remaining

    def remaining_case_resources(self, assignment: VerificationAssignment) -> dict[str, int | None]:
        """The global unreserved balance excludes the active lease; add its unspent part once."""
        local = self.remaining_budget(assignment)
        return {
            resource.value: None if case_left is None or child_left is None else case_left + child_left
            for resource in self.budget.limits
            for case_left, child_left in [(self.budget.remaining(resource), local.get(resource.value, 0))]
        }

    def _remaining(self, assignment: VerificationAssignment, resource: BudgetResource) -> int | None:
        lease = assignment.budget.lease_ref
        reserved = self.budget.reservations.get(lease, {}).get(resource, 0)
        quota = next((q.limit for q in assignment.budget.quotas if q.resource == resource), 0)
        local = self._access_budgets.get(lease)
        if local is not None and resource in local.limits:
            return local.remaining(resource)
        limit = quota if reserved is None else reserved if quota is None else min(reserved, quota)
        return None if limit is None else max(0, limit - self._usage.get(lease, {}).get(resource, 0))

    def _charge(self, assignment: VerificationAssignment, resource: BudgetResource) -> None:
        self.authorize_turn(assignment)
        if self._remaining(assignment, resource) == 0:
            raise BudgetExceeded(resource.value)
        usage = self._usage[assignment.budget.lease_ref]
        usage[resource] = usage.get(resource, 0) + 1


    def receive_report(self, report: VerificationReport) -> VerificationReport:
        from anthill.communication.delivery import matches_assignment

        assignment = self._assignments.get(report.assignment_ref)
        if assignment is None:
            raise PermissionDenied("ASSIGNMENT_NOT_FOUND")
        if (
            report.case_id != self.case.case_id or report.request_ref != assignment.request_ref
            or not matches_assignment(report, assignment, self.request)
        ):
            raise PermissionDenied("VERIFICATION_REPORT_MISMATCH")
        return report


type IssueVerification = Callable[
    [CaseRecord, InvestigationScope, VerificationRequestPayload, Sequence[InvestigationTarget], BudgetLedger],
    tuple[VerificationAssignment, VerificationHost],
]


def open_verification(
    case: CaseRecord,
    scope: InvestigationScope,
    goal: VerificationRequestPayload,
    targets: Sequence[InvestigationTarget],
    budget: BudgetLedger,
    *,
    authorization_ref: str,
    capabilities: CapabilityRegistry,
    quotas: Mapping[BudgetResource, int | None],
    research: bool,
    wall_time_seconds: int,
) -> tuple[VerificationAssignment, VerificationHost]:
    """Attenuate a live parent grant and reserve a metered verification lease."""
    now = datetime.now(UTC)
    assignment_ref = f"assignment:{uuid4()}"
    granted_scope = grant_exact_targets(
        scope,
        targets,
        scope_id=f"{assignment_ref}:grant",
        rationale="exact verification selectors reviewed against the active scope",
    )
    permissions = ReadPermissionPolicy.for_task(case.task)
    protected = protected_resources(budget, "verification")
    settlement = protected_resources(budget, "settlement")
    resources = (set(quotas) | set(ACCESS_RESOURCES) | {BudgetResource.LLM_CALL}) & budget.limits.keys()
    resources.discard(BudgetResource.SCOPE_PIVOT)  # Case/GDA only; no HVA lease.
    remaining = {resource: budget.remaining(resource) for resource in sorted(resources)}
    local_quotas = {
        resource: None if amount is None else amount + protected.get(resource, 0)
        for resource, amount in remaining.items()
    }
    calls = local_quotas.get(BudgetResource.LLM_CALL, 0)
    if calls is None and not research:
        raise BudgetExceeded("VERIFICATION_REQUIRES_FINITE_CASE_MODEL_BUDGET")
    combined_calls = None if calls is None else calls + settlement.get(BudgetResource.LLM_CALL, 0)
    if combined_calls is not None and (not calls or combined_calls < 2):
        raise BudgetExceeded("VERIFICATION_REQUIRES_REPORT_AND_PARENT_FOLLOW_UP")
    if (
        BudgetResource.MODEL_RAW_BYTES in budget.limits
        and local_quotas.get(BudgetResource.MODEL_RAW_BYTES, 0) == 0
    ):
        raise BudgetExceeded("MODEL_RAW_BYTES")
    # Two calls can fund a report using existing material and a parent decision.
    # A third call adds one investigation or independent evaluation opportunity.
    if research:
        # A finite Case keeps the GDA decision reserve. An open Case
        # grants an uncapped, metered lease; time and authority still apply.
        if BudgetResource.LLM_CALL not in budget.limits:
            raise BudgetExceeded("VERIFICATION_REQUIRES_FINITE_CASE_MODEL_BUDGET")
        if calls is not None and combined_calls is not None:
            local_quotas[BudgetResource.LLM_CALL] = min(calls, combined_calls - 1)
    else:
        assert calls is not None and combined_calls is not None
        parent_calls = 2 if combined_calls >= 4 else 1
        local_quotas[BudgetResource.LLM_CALL] = min(
            calls, combined_calls - parent_calls, 2 * combined_calls // 3,
        )
    if not local_quotas:
        raise BudgetExceeded("VERIFICATION_BUDGET_EXHAUSTED")
    source = {resource: min(amount, local_quotas.get(resource, 0) if remaining.get(resource, 0) is not None else amount)
              for resource, amount in protected.items()}
    set_protected_resources(budget, "verification", {
        resource: amount - source[resource] for resource, amount in protected.items()
        if amount > source[resource]
    })
    try:
        assignment = issue_verification_assignment(
            goal=goal,
            case=case,
            requested_scope=scope,
            active_scope=scope,
            granted_scope=granted_scope,
            host_authorized_operations=case.task.allowed_operations,
            installed_operations=capabilities.operations | {READ_CLI},
            observation_operations=capabilities.operations | {READ_CLI},
            allow_normalized_config=True,
            case_budget=budget,
            quotas=local_quotas,
            assignment_ref=assignment_ref,
            authorization_ref=authorization_ref,
            budget_lease_ref=f"lease:{uuid4()}",
            now=now,
            deadline=now + timedelta(seconds=wall_time_seconds),
            wall_time_seconds=wall_time_seconds,
        )
    except BaseException:
        set_protected_resources(budget, "verification", protected)
        raise
    try:
        host = VerificationHost(
            request=goal,
            case=case,
            active_scope=scope,
            diagnosis_revision=goal.diagnosis_revision,
            assignments={assignment.assignment_ref: assignment},
            budget=budget,
            permissions=permissions,
            capabilities=capabilities,
            now=lambda: datetime.now(UTC),
            protected_lease={resource: amount for resource, amount in source.items() if amount},
        )
    except BaseException:
        budget.release(assignment.budget.lease_ref)
        set_protected_resources(budget, "verification", protected)
        raise
    return assignment, host
