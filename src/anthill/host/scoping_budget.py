"""Host resource constraints and archive bounds for real Scoping invocations."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from math import isfinite
from typing import TYPE_CHECKING

from anthill.communication.messages import SCOPING_ROLE

from anthill.contracts.enums import BudgetResource
from anthill.contracts.topology_update import MAX_STRUCTURAL_ASSERTIONS

if TYPE_CHECKING:
    from anthill.contracts.verification import VerificationAssignment
    from anthill.host.budget import BudgetLedger
    from anthill.host.verification_host import VerificationHost

SCOPING_BATCH_UPDATES = 1
SCOPING_BATCH_HANDOFFS = 1
SCOPING_BATCH_INDEPENDENT_ACTIONS = 4
SCOPING_MAX_RETRIES = 1


@dataclass(frozen=True, slots=True)
class ScopingLimits:
    max_reads: int | None = None
    max_calls: int | None = 18
    max_accesses: int | None = None
    max_raw_bytes: int | None = 64 * 1024
    seconds: float | None = 180
    case_reserve: tuple[tuple[BudgetResource, int], ...] = (
        (BudgetResource.LLM_CALL, 3),
        (BudgetResource.NETWORK_READ, 2),
        (BudgetResource.EVIDENCE_ACCESS, 16),
        (BudgetResource.ARCHIVE_SCAN_BYTES, 16 * 1024 * 1024),
        (BudgetResource.MODEL_RAW_BYTES, 32 * 1024),
    )
    parent_reserve: tuple[tuple[BudgetResource, int], ...] = (
        (BudgetResource.LLM_CALL, 1),
        (BudgetResource.EVIDENCE_ACCESS, 1),
        (BudgetResource.ARCHIVE_SCAN_BYTES, 2 * 1024 * 1024),
        (BudgetResource.MODEL_RAW_BYTES, 4 * 1024),
    )
    working_set_bytes: int | None = None
    wide_topology: bool = False

    def __post_init__(self) -> None:
        if any(value is not None and (type(value) is not int or value < 0) for value in (
            self.max_reads, self.max_calls, self.max_accesses, self.max_raw_bytes,
        )):
            raise ValueError("Scoping limits must be nonnegative")
        if self.working_set_bytes is not None and (
            type(self.working_set_bytes) is not int or self.working_set_bytes <= 0
        ):
            raise ValueError("Scoping working_set_bytes must be a positive integer")
        if self.seconds is not None and (not isfinite(self.seconds) or self.seconds <= 0):
            raise ValueError("Scoping needs a positive time limit")
        for reserve in (self.case_reserve, self.parent_reserve):
            if len(dict(reserve)) != len(reserve) or any(amount < 0 for _, amount in reserve):
                raise ValueError("Scoping reserves must be unique and nonnegative")


INITIAL_SCOPING_LIMITS = ScopingLimits(max_calls=8, max_raw_bytes=24 * 1024)

RESEARCH_SCOPING_LIMITS = ScopingLimits(
    max_reads=None, max_calls=None, max_accesses=None, max_raw_bytes=None, seconds=None, wide_topology=True,
)

DELEGATED_SCOPING_LIMITS = ScopingLimits(
    max_calls=12, seconds=60,
    case_reserve=((BudgetResource.LLM_CALL, 1),),
)


def scoping_archive_record_limit(attempts: int) -> int:
    """Bound private records from the Initial pass's fixed call allowance.

    Each charged attempt can yield one trusted assistant. An admitted batch
    contributes up to six native outcomes (including one aggregate), plus four
    private assertion outcomes with no synthetic native tool messages.
    Feedback wire is recorded once per later attempt, including retries; there
    is no prior feedback on the first attempt. Reserve its unused slot for a
    final eligible wire captured before a debit that fails. Terminal handoff
    uses a batch slot; the Case termination event resides in ordinary Trace.
    """
    outcomes = SCOPING_BATCH_UPDATES + SCOPING_BATCH_HANDOFFS + SCOPING_BATCH_INDEPENDENT_ACTIONS
    return attempts * (1 + outcomes + MAX_STRUCTURAL_ASSERTIONS + 1)


def scoping_usage(
    case: BudgetLedger, parent: tuple[VerificationAssignment, VerificationHost] | None,
) -> dict[str, int]:
    if parent:
        assignment, host = parent
        return host.resource_usage(assignment)
    return {resource.value: amount for resource, amount in case.used.items()}


def parent_call_capacity(
    balance: int | None, *, limits: ScopingLimits, role_limit: Callable[[str], int | None],
) -> int | None:
    """Nested calls spend the existing lease, leaving at least one real HVA decision."""
    capacities = []
    if balance is not None:
        reserve = max(1, dict(limits.parent_reserve).get(BudgetResource.LLM_CALL, 0))
        capacities.append(balance - reserve)
    if (parent := role_limit("diagnosis.verifier")) is not None:
        capacities.append(parent - 1)
    if (child := role_limit(SCOPING_ROLE)) is not None:
        capacities.append(child)
    return max(0, min(capacities)) if capacities else None


def scoping_availability(
    resource: BudgetResource, *, case: BudgetLedger, limits: ScopingLimits,
    initial_usage: Mapping[str, int], parent: tuple[VerificationAssignment, VerificationHost] | None,
    scoping_only: bool, role_limit: Callable[[str], int | None], model_calls_remaining: Callable[[], int | None],
) -> int | float | None:
    """Keep parent reserves inside their own lease and subtract each charge once."""
    counter = resource in (BudgetResource.NETWORK_READ, BudgetResource.EVIDENCE_ACCESS)
    case_available = case.remaining(resource) if counter else case.available(resource)
    used = case.used.get(resource, 0) - initial_usage.get(resource.value, 0)
    parent_available = None
    if parent:
        assignment, host = parent
        parent_used = host.resource_usage(assignment).get(resource.value, 0)
        used = parent_used - initial_usage.get(resource.value, 0)
        reserved = case.reservations.get(assignment.budget.lease_ref, {}).get(resource, 0)
        if case_available is not None:
            case_available += (reserved or 0) - parent_used
        parent_balance = host.remaining_budget(assignment).get(resource.value, 0)
        if resource is BudgetResource.LLM_CALL:
            parent_available = parent_call_capacity(parent_balance, limits=limits, role_limit=role_limit)
        elif parent_balance is not None:
            parent_available = parent_balance - dict(limits.parent_reserve).get(resource, 0)
    case_reserve = 0 if parent or scoping_only else dict(limits.case_reserve).get(resource, 0)
    available = None if case_available is None else case_available - case_reserve
    if parent_available is not None:
        available = parent_available if available is None else min(available, parent_available)
    if resource is BudgetResource.LLM_CALL and not parent:
        if (backend := model_calls_remaining()) is not None:
            available = backend if available is None else min(available, backend)
    local = {
        BudgetResource.NETWORK_READ: limits.max_reads,
        BudgetResource.LLM_CALL: limits.max_calls,
        BudgetResource.EVIDENCE_ACCESS: limits.max_accesses,
        BudgetResource.MODEL_RAW_BYTES: limits.max_raw_bytes,
    }.get(resource)
    if local is not None:
        available = local - used if available is None else min(available, local - used)
    return None if available is None else max(0, available)
