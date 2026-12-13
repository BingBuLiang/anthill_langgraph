"""Host authority for read-only assignment scope, exact selectors and budget."""

from collections.abc import Collection, Mapping
from datetime import datetime, timedelta

from anthill.host.budget import BudgetLedger
from anthill.contracts.case import CaseRecord
from anthill.contracts.enums import (
    BudgetResource,
    CaseStatus,
)
from anthill.contracts.errors import (
    ContractViolation,
    PermissionDenied,
)
from anthill.contracts.verification import LocalBudgetGrant, ResourceQuota, VerificationAssignment
from anthill.communication.messages import VerificationRequestPayload
from anthill.contracts.scopes import InvestigationScope, InvestigationTarget
from anthill.network.capabilities import READ_DEVICE_CONFIG


def issue_verification_assignment(
    *,
    goal: VerificationRequestPayload,
    case: CaseRecord,
    requested_scope: InvestigationScope,
    active_scope: InvestigationScope,
    granted_scope: InvestigationScope,
    host_authorized_operations: Collection[str],
    installed_operations: Collection[str],
    case_budget: BudgetLedger,
    quotas: Mapping[BudgetResource, int | None],
    assignment_ref: str,
    authorization_ref: str,
    budget_lease_ref: str,
    now: datetime,
    deadline: datetime,
    wall_time_seconds: int,
    observation_operations: Collection[str] = (),
    allow_normalized_config: bool = False,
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
    if (
        not isinstance(wall_time_seconds, int)
        or isinstance(wall_time_seconds, bool)
        or wall_time_seconds <= 0
    ):
        raise ContractViolation("wall_time_seconds must be positive integer")
    if not quotas or any(
        not isinstance(r, BudgetResource) or (v is not None and (type(v) is not int or v < 0))
        for r, v in quotas.items()
    ):
        raise ContractViolation("quota values must be nonnegative integers or None")
    granted_quotas = {}
    for resource, request in quotas.items():
        if resource not in case_budget.limits:
            continue
        parent = case_budget.remaining(resource)
        granted_quotas[resource] = (
            request if parent is None else parent if request is None else min(parent, request)
        )
    if not granted_quotas:
        raise ContractViolation("no requested resources are allocated by parent")

    observable = (
        frozenset(observation_operations) & frozenset(installed_operations)
        & frozenset(host_authorized_operations) & case.task.allowed_operations
    ) - case.task.denied_operations
    grant = VerificationAssignment(
        assignment_ref=assignment_ref,
        request_ref=goal.request_ref, diagnosis_revision=goal.diagnosis_revision,
        granted_scope=granted_scope,
        observation_operations=observable,
        normalized_config_devices=(
            frozenset(device for device in granted_scope.devices
                      if active_scope.admits(InvestigationTarget(device=device)))
            if allow_normalized_config and READ_DEVICE_CONFIG in observable
            else frozenset()
        ),
        authorization_ref=authorization_ref,
        budget=LocalBudgetGrant(
            lease_ref=budget_lease_ref,
            quotas=tuple(ResourceQuota(resource=r, limit=v) for r, v in granted_quotas.items()),
            wall_time_seconds=wall_time_seconds,
            deadline_at=deadline,
        ),
        issued_at=now,
        expires_at=deadline,
    )
    # BudgetLedger.reserve is authoritative for remaining numerical quota.
    # The Host must serialize this with issuance/persistence under one transaction.
    case_budget.reserve_lease(budget_lease_ref, granted_quotas)
    return grant


def _check_assignment(
    assignment_ref: str,
    assignment: VerificationAssignment | None,
    revoked: Collection[str],
    case: CaseRecord,
    active_scope: InvestigationScope,
    diagnosis_revision: int,
    now: datetime,
) -> str | None:
    if assignment_ref in revoked:
        return 'ASSIGNMENT_REVOKED'
    if assignment is None or assignment.assignment_ref != assignment_ref:
        return 'ASSIGNMENT_NOT_FOUND'
    if case.case_id != assignment.granted_scope.case_id or active_scope.case_id != case.case_id:
        return 'CASE_MISMATCH'
    if case.status not in {CaseStatus.CREATED, CaseStatus.RUNNING}:
        return 'CASE_INACTIVE'
    if assignment.granted_scope.revision != active_scope.revision:
        return 'STALE_ASSIGNMENT_SCOPE'
    if (
        assignment.granted_scope.task_contract_revision != case.task.revision
        or active_scope.task_contract_revision != case.task.revision
    ):
        return 'STALE_TASK_CONTRACT'
    if assignment.diagnosis_revision != diagnosis_revision:
        return 'STALE_DIAGNOSIS_REVISION'
    deadline = min(
        assignment.expires_at,
        assignment.budget.deadline_at,
        assignment.issued_at + timedelta(seconds=assignment.budget.wall_time_seconds),
    )
    if not assignment.issued_at <= now < deadline:
        return 'ASSIGNMENT_INACTIVE'
    return None
