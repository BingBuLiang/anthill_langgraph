"""Reconcile expired discovery leases and reload the authoritative Case state."""

from dataclasses import dataclass
from datetime import UTC, datetime

from pydantic import Field

from anthill.case.budget import BudgetLedger
from anthill.case.context_pack import RecoveredDiscoveryFeedback, build_context_pack
from anthill.case.discovery import DiscoveryExecution
from anthill.case.discovery_progress import DiscoveryAttempt, DiscoveryProgress
from anthill.case.discovery_records import DiscoveryProgressEvent, DiscoveryRoundRecord
from anthill.case.discovery_state import (
    DiscoveryAttemptRecord,
    DiscoveryAttemptStatus,
    DiscoveryBinding,
)
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.base import StrictModel
from anthill.contracts.case import CaseRecord
from anthill.contracts.context import CaseContext, ContextNeedStatus
from anthill.contracts.context_pack import ContextEpochs, ContextPack
from anthill.contracts.errors import ContractViolation
from anthill.contracts.evidence import EvidenceRecord
from anthill.contracts.scopes import InvestigationScope
from anthill.network.capabilities import CapabilityRegistry, containerlab_capabilities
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
    context_pack: ContextPack
    binding: DiscoveryBinding | None = Field(exclude=True)
    query_history: tuple[DiscoveryAttempt, ...] = Field(exclude=True)


def recover_discovery(
    store: SQLiteDomainStore,
    case_id: str,
    *,
    now: datetime | None = None,
    capabilities: CapabilityRegistry | None = None,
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
        context = tx.context(case_id)
        network_view = tx.network_view(case_id)
        evidence = tx.evidence(case_id)
        executions = tx.executions(case_id)
        observations = tx.observations(case_id)
        binding = tx.discovery_binding(case_id)
        history = {
            record.evidence_id: record for record in tx.evidence(case_id, include_invalid=True)
        }

    feedback, epochs = _recover_feedback(context, rounds, events, executions, binding)
    return DiscoveryRecovery(
        case=case,
        scope=scope,
        context=context,
        network_view=network_view,
        budget=budget,
        evidence=evidence,
        attempts=attempts,
        executions=executions,
        events=events,
        next_round=next_round,
        context_pack=build_context_pack(
            case=case,
            scope=scope,
            context=context,
            network_view=network_view,
            ledger=_RecoveredEvidence(case_id, evidence, history),
            capabilities=capabilities if capabilities is not None else containerlab_capabilities(),
            budget=budget,
            budget_stage="DISCOVERY",
            epochs=epochs,
            discovery=feedback,
            observations=observations,
        ),
        binding=binding,
        query_history=tuple(query_history.values()),
    )


@dataclass(frozen=True, slots=True)
class _RecoveredEvidence:
    case_id: str
    active: tuple[EvidenceRecord, ...]
    history: dict[str, EvidenceRecord]

    def active_for_case(self, case_id: str) -> tuple[EvidenceRecord, ...]:
        return self.active if case_id == self.case_id else ()

    def get(self, evidence_id: str) -> EvidenceRecord | None:
        return self.history.get(evidence_id)


def _recover_feedback(
    context: CaseContext,
    rounds: tuple[DiscoveryRoundRecord, ...],
    events: tuple[DiscoveryProgressEvent, ...],
    executions: tuple[DiscoveryExecution, ...],
    binding: DiscoveryBinding | None,
) -> tuple[RecoveredDiscoveryFeedback | None, ContextEpochs]:
    epochs = (
        ContextEpochs()
        if binding is None
        else ContextEpochs(config_epoch=binding.config_epoch, state_epoch=binding.state_epoch)
    )
    last_event_round = max((event.round_number for event in events), default=0)
    last_round = rounds[-1] if rounds else None
    number = max(last_event_round, 0 if last_round is None else last_round.round_number)
    if number == 0:
        return None, epochs
    round_events = tuple(event for event in events if event.round_number == number)
    committed_ids = {event.request_id for event in round_events}
    round_executions = tuple(
        item
        for item in executions
        if item.admission.request is not None and item.admission.request.request_id in committed_ids
    )
    if number == 1 and not events:
        # F1 stored the initial round and its executions together before per-attempt events existed.
        round_executions = executions
    if round_events and round_events[-1].epochs is not None:
        epochs = round_events[-1].epochs
    complete = last_round if last_round is not None and last_round.round_number == number else None
    if complete is None:
        progress = DiscoveryProgress(
            new_evidence_refs=tuple(
                dict.fromkeys(
                    ref for event in round_events for ref in event.progress.new_evidence_refs
                )
            ),
            new_relation_refs=tuple(
                dict.fromkeys(
                    ref for event in round_events for ref in event.progress.new_relation_refs
                )
            ),
            changed_need_ids=tuple(
                dict.fromkeys(
                    ref for event in round_events for ref in event.progress.changed_need_ids
                )
            ),
            remaining_need_ids=tuple(need.need_id for need in context.open_needs),
        )
    else:
        progress = complete.progress
        epochs = complete.epochs or epochs
    resolved = tuple(
        need.need_id
        for need in context.needs
        if need.status is ContextNeedStatus.RESOLVED and need.need_id in progress.changed_need_ids
    )
    return RecoveredDiscoveryFeedback(
        case_id=context.case_id,
        round_number=number,
        progress=progress,
        executions=round_executions,
        increments=tuple(event.increment for event in round_events if event.increment is not None),
        skips=() if complete is None else complete.skips,
        deferred=() if complete is None else complete.deferred,
        resolved_need_ids=resolved if complete is None else complete.resolved_need_ids or resolved,
    ), epochs
