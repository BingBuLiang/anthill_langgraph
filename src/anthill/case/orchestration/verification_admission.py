"""Host authority for read-only assignment scope, exact selectors and budget."""

import json
from collections.abc import Collection, Mapping
from datetime import datetime, timedelta

from pydantic import ValidationError

from anthill.case.budget import BudgetLedger
from anthill.contracts.case import CaseRecord
from anthill.contracts.enums import (
    BudgetResource,
    CaseStatus,
    PrefixQuerySemantics,
)
from anthill.contracts.errors import (
    ContractViolation,
    PermissionDenied,
)
from anthill.contracts.goals import (
    LocalBudgetGrant,
    ResourceQuota,
    VerificationAssignment,
    VerificationRequestPayload,
)
from anthill.contracts.network import READ_CLI, ReadRequest, ReadScope
from anthill.contracts.scopes import InvestigationScope, InvestigationTarget
from anthill.network.capabilities import (
    READ_BGP_PEER,
    READ_BGP_ROUTE,
    READ_DEVICE_CONFIG,
    READ_IP_ROUTE,
    READ_VRRP_STATUS,
)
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


_OPTION_SELECTORS = frozenset(
    {
        "vrf",
        "afi_safi",
        "stage",
        "table",
        "peer",
        "prefix",
        "policy_name",
        "interface",
        "vrid",
        "family",
        "sequence",
    }
)

def _read_target(
    device: str, scope: ReadScope, args: Mapping[str, object],
) -> InvestigationTarget | None:
    # `semantics` 是查询语义（怎么读），不参与目标身份比对，先摘出去。
    selectors = {key: value for key, value in args.items() if key != "semantics"}
    if not _OPTION_SELECTORS.issuperset(selectors):
        return None
    # 只接受标量；bool 是 int 的子类，必须单独排除，否则 True 会被当成 1。
    if any(
        isinstance(value, bool) or not isinstance(value, str | int)
        for value in selectors.values()
    ):
        return None
    try:
        return InvestigationTarget.model_validate(
            scope.model_dump() | {"device": device} | selectors
        )
    except ValidationError:
        return None


# Selectors defined by the read capabilities. Semantic subjects such as a
# policy name may coexist on a Goal target without being a query selector.
_NETWORK_READ_SELECTORS = {
    READ_BGP_PEER: ("vrf", "afi_safi", "peer"),
    READ_BGP_ROUTE: ("vrf", "afi_safi", "table", "peer", "prefix"),
    READ_IP_ROUTE: ("vrf", "afi_safi", "table", "prefix"),
}


def observation_grant_target(operation: str, target: InvestigationTarget) -> InvestigationTarget:
    fields = _NETWORK_READ_SELECTORS.get(operation)
    if fields is None:
        return target
    selectors = {name: getattr(target, name) for name in fields}
    if operation == READ_BGP_ROUTE and target.stage is not None:
        stage_tables = {
            "bgp_import": {"adj_rib_in_pre_policy", "adj_rib_in_post_policy"},
            "bgp_export": {"adj_rib_out"},
        }
        if target.table not in stage_tables.get(target.stage, ()):
            # A stage without a matching read view does not authorize one implicitly.
            selectors["stage"] = target.stage
    return InvestigationTarget(device=target.device, **selectors)


def observation_target(request: ReadRequest) -> InvestigationTarget | None:
    """Map the actual query scope without borrowing selectors from a premise."""
    if request.operation in {READ_CLI, READ_DEVICE_CONFIG, READ_VRRP_STATUS}:
        if request.operation == READ_VRRP_STATUS and request.args:
            return None
        return InvestigationTarget(device=request.device) if request.scope == ReadScope() else None
    prefix_semantics = request.args.get("semantics", PrefixQuerySemantics.EXACT_PREFIX)
    if (
        not isinstance(prefix_semantics, str)
        or prefix_semantics.casefold() != PrefixQuerySemantics.EXACT_PREFIX
    ):
        return None
    return _read_target(request.device, request.scope, request.args)


def read_option_key(request: ReadRequest) -> str:
    # A BGP config read fetches a device section regardless of the serving Claim's selectors.
    scope = None if request.operation == READ_DEVICE_CONFIG else request.scope.model_dump()
    return json.dumps([request.operation, request.device, scope, request.args or {}],
                      sort_keys=True, separators=(",", ":"))
