"""Reconcile expired discovery leases and reload the authoritative Case state."""

from datetime import UTC, datetime

from pydantic import Field

from anthill.case.budget import BudgetLedger
from anthill.case.discovery import DiscoveryExecution
from anthill.case.discovery_progress import DiscoveryAttempt, DiscoveryProgressEvent
from anthill.case.discovery_state import (
    DiscoveryAttemptRecord,
    DiscoveryAttemptStatus,
    DiscoveryBinding,
)
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.base import StrictModel
from anthill.contracts.case import CaseRecord
from anthill.contracts.context import CaseContext
from anthill.contracts.errors import ContractViolation
from anthill.contracts.evidence import EvidenceRecord
from anthill.contracts.scopes import InvestigationScope
from anthill.network.context import NetworkContextView


class DiscoveryRecovery(StrictModel):
    case: CaseRecord
    scope: InvestigationScope
    context: CaseContext
    network_view: NetworkContextView
    budget: BudgetLedger
    evidence: tuple[EvidenceRecord, ...]
    attempts: tuple[DiscoveryAttemptRecord, ...]
    executions: tuple[DiscoveryExecution, ...]
    events: tuple[DiscoveryProgressEvent, ...]
    next_round: int
    binding: DiscoveryBinding | None = Field(exclude=True)
    query_history: tuple[DiscoveryAttempt, ...] = Field(exclude=True)


def recover_discovery(
    store: SQLiteDomainStore, case_id: str, *, now: datetime | None = None
) -> DiscoveryRecovery:
    """Release expired undelivered work and settle potentially executed work once."""
    with store.transaction() as tx:
        try:
            case = tx.get(case_id)
        except KeyError as exc:
            raise ContractViolation(f"UNKNOWN_CASE: {case_id}") from exc
        try:
            revision, budget = tx.budget(case_id, "DISCOVERY")
        except KeyError as exc:
            raise ContractViolation(f"DISCOVERY_BUDGET_NOT_FOUND: {case_id}") from exc
        current_time = now if now is not None else datetime.now(UTC)
        changed_budget = False
        for attempt in tx.discovery_attempts(case_id, in_flight=True):
            if attempt.lease_expires_at > current_time:
                continue
            key = attempt.admission.reservation_key
            reserved = dict(attempt.admission.reserved)
            if (
                key is None
                or budget.reservations.get(key) != reserved
                or tx.execution(case_id, attempt.attempt_id) is not None
            ):
                raise ContractViolation(f"DISCOVERY_RECOVERY_INCONSISTENT: {attempt.attempt_id}")
            if attempt.status is DiscoveryAttemptStatus.RESERVED:
                budget.release(key)
                status = DiscoveryAttemptStatus.RELEASED
            else:
                budget.commit(key, reserved)
                status = DiscoveryAttemptStatus.UNCERTAIN
            tx.transition_discovery_attempt(attempt, status)
            changed_budget = True
        if changed_budget:
            tx.replace_budget(case_id, "DISCOVERY", budget, expected_revision=revision)

        scope = tx.scope(case_id)
        attempts = tx.discovery_attempts(case_id)
        events = tx.discovery_events(case_id)
        rounds = tx.discovery_rounds(case_id)
        next_round = (
            max(
                (
                    *(attempt.round_number for attempt in attempts),
                    *(event.round_number for event in events),
                    *(record.round_number for record in rounds),
                ),
                default=0,
            )
            + 1
        )
        query_history: dict[str, DiscoveryAttempt] = {}
        latest = rounds[-1] if rounds else None
        if latest is not None and latest.scope_revision == scope.revision:
            query_history.update((item.query_key, item) for item in latest.attempts)
        for event in events:
            if (
                event.scope_revision == scope.revision
                and event.attempt is not None
                and (latest is None or event.round_number > latest.round_number)
            ):
                query_history[event.attempt.query_key] = event.attempt
        return DiscoveryRecovery(
            case=case,
            scope=scope,
            context=tx.context(case_id),
            network_view=tx.network_view(case_id),
            budget=budget,
            evidence=tx.evidence(case_id),
            attempts=attempts,
            executions=tx.executions(case_id),
            events=events,
            next_round=next_round,
            binding=tx.discovery_binding(case_id),
            query_history=tuple(query_history.values()),
        )
