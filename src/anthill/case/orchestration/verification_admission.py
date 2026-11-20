"""Illustrative Host admission boundary (not a replacement for the Gateway guard).

Trust boundary: only the Host invokes issue(). Source parameters must be fetched
from authoritative repositories, never copied unverified from Agent JSON.
Persistence of assignment + budget reservation must be transactionally designed
when the project adopts a database-backed Host.
"""
from collections.abc import Collection, Mapping
from datetime import datetime

from anthill.case.budget import BudgetLedger
from anthill.contracts.case import CaseRecord
from anthill.contracts.enums import BudgetResource
from anthill.contracts.errors import ContractViolation, PermissionDenied, UnsupportedCapability
from anthill.contracts.goals import (
    LocalBudgetGrant, ResourceQuota,
    VerificationAssignment, VerificationGoal,
)
from anthill.contracts.scopes import InvestigationScope


def issue_verification_assignment(
    *,
    goal: VerificationGoal,
    case: CaseRecord,
    requested_scope: InvestigationScope,
    active_scope: InvestigationScope,
    granted_scope: InvestigationScope,
    requested_operations: Collection[str],
    host_authorized_operations: Collection[str],
    installed_operations: Collection[str],
    case_budget: BudgetLedger,
    quotas: Mapping[BudgetResource, int],
    assignment_ref: str,
    authorization_ref: str,
    budget_lease_ref: str,
    now: datetime,
    deadline: datetime,
    wall_time_seconds: int,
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
    if not set(granted_scope.targets).issubset(requested_scope.targets):
        raise PermissionDenied("granted scope widens requested scope")
    if not set(granted_scope.targets).issubset(active_scope.targets):
        raise PermissionDenied("granted scope widens active Host scope")
    if not set(granted_scope.path_refs).issubset(requested_scope.path_refs):
        raise PermissionDenied("granted path widens requested scope")
    if not set(granted_scope.path_refs).issubset(active_scope.path_refs):
        raise PermissionDenied("granted path widens active Host scope")
    if not granted_scope.devices.issubset(case.task.readable_devices):
        raise PermissionDenied("scope contains unreadable devices")
    if granted_scope.devices.intersection(case.task.denied_read_devices):
        raise PermissionDenied("scope contains denied devices")
    if not set(requested_operations).issubset(installed_operations):
        raise UnsupportedCapability("goal requested unknown operations")
    if not set(requested_operations).issubset(host_authorized_operations):
        raise PermissionDenied("goal requested unauthorized operations")
    if not isinstance(wall_time_seconds, int) or isinstance(wall_time_seconds, bool) or wall_time_seconds <= 0:
        raise ContractViolation("wall_time_seconds must be positive integer")
    if not quotas or any(not isinstance(r, BudgetResource) or not isinstance(v, int)
                         or isinstance(v, bool) or v <= 0 for r, v in quotas.items()):
        raise ContractViolation("quota values must be positive integers")

    grant = VerificationAssignment(
        assignment_ref=assignment_ref,
        goal=goal,
        granted_scope=granted_scope,
        allowed_operations=frozenset(requested_operations),
        authorization_ref=authorization_ref,
        budget=LocalBudgetGrant(
            lease_ref=budget_lease_ref,
            quotas=tuple(ResourceQuota(resource=r, limit=v) for r, v in quotas.items()),
            wall_time_seconds=wall_time_seconds,
            deadline_at=deadline,
        ),
        issued_at=now,
        expires_at=deadline,
    )
    # BudgetLedger.reserve is authoritative for remaining numerical quota.
    # The Host must serialize this with issuance/persistence under one transaction.
    case_budget.reserve(budget_lease_ref, dict(quotas))
    return grant
