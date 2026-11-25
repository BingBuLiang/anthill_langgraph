"""SQLite commit boundary for a single discovery pass."""

from asyncio import to_thread
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from anthill.case.admission import DiscoveryAdmission
from anthill.case.budget import BudgetLedger
from anthill.case.discovery import DiscoveryCommit, DiscoveryExecution, DiscoveryPass
from anthill.case.discovery_progress import DiscoveryAttempt, DiscoveryProgress
from anthill.case.discovery_records import DiscoveryProgressEvent, DiscoveryRoundRecord
from anthill.case.discovery_state import (
    DiscoveryAction,
    DiscoveryAttemptRecord,
    DiscoveryAttemptStatus,
    discovery_action,
)
from anthill.case.inventory import AttestedInventory
from anthill.case.sqlite_store import DomainTransaction, SQLiteDomainStore
from anthill.contracts.context import CaseContext, ContextNeedStatus
from anthill.contracts.context_pack import ContextEpochs
from anthill.contracts.errors import ContractViolation
from anthill.contracts.evidence import EvidenceRecord
from anthill.contracts.scopes import InvestigationScope
from anthill.network.context import NetworkContextView


class SQLiteDiscoveryPersistence:
    """Track the last committed revisions while the Host runs one pass."""

    def __init__(
        self,
        store: SQLiteDomainStore,
        *,
        scope: InvestigationScope,
        context: CaseContext,
        network_view: NetworkContextView,
        inventory: AttestedInventory | None = None,
        epochs: ContextEpochs | None = None,
        lease_duration: timedelta = timedelta(minutes=2),
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        if lease_duration <= timedelta(0):
            raise ValueError("discovery lease duration must be positive")
        self._lease_duration = lease_duration
        self._now = now
        self._lease_token = uuid4().hex
        self._store = store
        self._scope = scope
        self._context = context
        self._view = network_view
        self._inventory = inventory
        self._epochs = epochs

    async def prepare_attempt(
        self,
        admission: DiscoveryAdmission,
        *,
        query_key: str,
        round_number: int,
        evidence_before: tuple[EvidenceRecord, ...],
        budget_before: BudgetLedger,
    ) -> DiscoveryExecution | None:
        """Reserve durably, then mark RUNNING before the Gateway can dispatch."""
        action = discovery_action(admission, self._scope, query_key)
        request = admission.request
        if request is None:
            raise ContractViolation("discovery attempt requires an admitted request")
        attempt = DiscoveryAttemptRecord(
            case_id=action.case_id,
            attempt_id=request.request_id,
            action_id=action.action_id,
            round_number=round_number,
            admission=admission,
            lease_token=self._lease_token,
            lease_expires_at=self._now() + self._lease_duration,
        )
        committed = await to_thread(
            self._reserve_attempt, action, attempt, evidence_before, budget_before
        )
        if committed is None:
            await to_thread(self._start_attempt, attempt)
        return committed

    def _reserve_attempt(
        self,
        action: DiscoveryAction,
        attempt: DiscoveryAttemptRecord,
        evidence_before: tuple[EvidenceRecord, ...],
        budget_before: BudgetLedger,
    ) -> DiscoveryExecution | None:
        case_id = action.case_id
        with self._store.transaction() as tx:
            existing = tx.discovery_attempt(case_id, attempt.attempt_id)
            if existing is not None and existing.action_id == action.action_id:
                tx.register_action(action)
            if existing is not None and (
                existing.action_id != action.action_id
                or existing.admission != attempt.admission
                or existing.round_number != attempt.round_number
            ):
                raise ContractViolation(f"DISCOVERY_ATTEMPT_CONFLICT: {attempt.attempt_id}")
            committed = tx.execution(case_id, attempt.attempt_id)
            if committed is not None:
                if committed.admission != attempt.admission or (
                    existing is not None and existing.status is not DiscoveryAttemptStatus.COMMITTED
                ):
                    raise ContractViolation(f"DISCOVERY_ATTEMPT_CONFLICT: {attempt.attempt_id}")
                return committed
            if existing is not None or tx.discovery_attempts(case_id, in_flight=True):
                raise ContractViolation(f"DISCOVERY_RECOVERY_REQUIRED: {case_id}")
            self._require_snapshot(tx, evidence_before)
            need = self._context.need(attempt.admission.need_id)
            if need is None or need.terminal:
                raise ContractViolation(f"DISCOVERY_NEED_NOT_OPEN: {attempt.admission.need_id}")
            tx.register_action(action)
            revision, budget = tx.budget(case_id, "DISCOVERY")
            if budget != budget_before:
                raise ContractViolation(f"BUDGET_REVISION_CONFLICT: {case_id}/DISCOVERY")
            reservation = attempt.admission.reservation_key
            if reservation is None:
                raise ContractViolation("discovery attempt requires a reservation key")
            budget.reserve(reservation, dict(attempt.admission.reserved))
            tx.replace_budget(case_id, "DISCOVERY", budget, expected_revision=revision)
            tx.create_discovery_attempt(attempt)
            return None

    def _start_attempt(self, expected: DiscoveryAttemptRecord) -> None:
        with self._store.transaction() as tx:
            current = tx.discovery_attempt(expected.case_id, expected.attempt_id)
            reserved = self._require_lease(current, DiscoveryAttemptStatus.RESERVED)
            tx.transition_discovery_attempt(reserved, DiscoveryAttemptStatus.RUNNING)

    def _require_lease(
        self, attempt: DiscoveryAttemptRecord | None, status: DiscoveryAttemptStatus
    ) -> DiscoveryAttemptRecord:
        if (
            attempt is None
            or attempt.status is not status
            or attempt.lease_token != self._lease_token
            or attempt.lease_expires_at <= self._now()
        ):
            raise ContractViolation("DISCOVERY_LEASE_LOST")
        return attempt

    async def commit_attempt(
        self,
        execution: DiscoveryExecution,
        result: DiscoveryCommit,
        *,
        round_number: int,
        progress: DiscoveryProgress,
        attempt: DiscoveryAttempt,
        evidence_before: tuple[EvidenceRecord, ...],
        budget_before: BudgetLedger,
    ) -> DiscoveryExecution:
        request = execution.admission.request
        if request is None:
            raise ContractViolation("discovery commit requires an admitted request")
        event = DiscoveryProgressEvent(
            request_id=request.request_id,
            round_number=round_number,
            progress=progress,
            scope_revision=self._scope.revision,
            attempt=attempt,
            increment=result.increment,
            epochs=self._epochs,
        )
        committed, written = await to_thread(
            self._commit_attempt, execution, result, event, evidence_before, budget_before
        )
        if written:
            self._context = result.context
            self._view = result.network_view
        return committed

    def _commit_attempt(
        self,
        execution: DiscoveryExecution,
        result: DiscoveryCommit,
        event: DiscoveryProgressEvent,
        evidence_before: tuple[EvidenceRecord, ...],
        budget_before: BudgetLedger,
    ) -> tuple[DiscoveryExecution, bool]:
        case_id = self._scope.case_id
        observation = execution.observation
        reservation = execution.admission.reservation_key
        if (
            observation is None
            or observation.case_id != case_id
            or reservation is None
            or result.context.case_id != case_id
            or result.network_view.case_id != case_id
        ):
            raise ContractViolation("discovery commit requires a same-Case observation and budget")
        with self._store.transaction() as tx:
            existing = tx.execution(case_id, event.request_id)
            attempt = tx.discovery_attempt(case_id, event.request_id)
            if existing is not None:
                if existing != execution or (
                    attempt is not None and attempt.status is not DiscoveryAttemptStatus.COMMITTED
                ):
                    raise ContractViolation(f"DISCOVERY_ATTEMPT_CONFLICT: {event.request_id}")
                return existing, False
            running = self._require_lease(attempt, DiscoveryAttemptStatus.RUNNING)
            if (
                running.admission != execution.admission
                or running.round_number != event.round_number
            ):
                raise ContractViolation(f"DISCOVERY_ATTEMPT_CONFLICT: {event.request_id}")
            self._require_snapshot(tx, evidence_before)

            tx.append_observation(observation)
            for record in result.evidence:
                if record.case_id != case_id or record.observation_id != observation.observation_id:
                    raise ContractViolation(
                        f"DISCOVERY_EVIDENCE_SOURCE_MISMATCH: {record.evidence_id}"
                    )
                tx.append_evidence(record)
            # 失效事件与证据同事务写入：崩溃恢复后账本状态保持一致（append-only）。
            for invalidation in result.invalidations:
                tx.append_invalidation(case_id, invalidation)
            registered = tx.register_relations(
                case_id,
                result.network_view.relations[len(self._view.relations) :],
                expected_revision=self._view.revision,
            )
            if registered.view != result.network_view:
                raise ContractViolation(f"NETWORK_VIEW_REVISION_CONFLICT: {case_id}")
            self._commit_context(tx, result.context)

            revision, budget = tx.budget(case_id, "DISCOVERY")
            expected_budget = replace(budget_before)
            expected_budget.reserve(reservation, dict(execution.admission.reserved))
            if budget != expected_budget:
                raise ContractViolation(f"BUDGET_REVISION_CONFLICT: {case_id}/DISCOVERY")
            budget.commit(reservation, dict(execution.committed))
            tx.replace_budget(case_id, "DISCOVERY", budget, expected_revision=revision)

            tx.append_execution(execution)
            tx.append_discovery_event(case_id, event)
            tx.transition_discovery_attempt(running, DiscoveryAttemptStatus.COMMITTED)
        return execution, True

    async def finish_round(
        self, result: DiscoveryPass, *, active_evidence: tuple[EvidenceRecord, ...]
    ) -> None:
        await to_thread(self._finish_round, result, active_evidence)

    def _finish_round(
        self, result: DiscoveryPass, active_evidence: tuple[EvidenceRecord, ...]
    ) -> None:
        with self._store.transaction() as tx:
            if tx.discovery_attempts(result.case_id, in_flight=True):
                raise ContractViolation(f"DISCOVERY_LEASE_ACTIVE: {result.case_id}")
            self._require_snapshot(tx, active_evidence)
            self._commit_context(tx, result.context)
            if result.scope is not None and result.scope != self._scope:
                tx.replace_scope(result.scope, self._scope.revision)
            tx.append_discovery_round(
                result.case_id,
                DiscoveryRoundRecord(
                    round_number=result.round_number,
                    progress=result.progress,
                    attempts=result.attempts,
                    scope_revision=self._scope.revision,
                    skips=result.skips,
                    deferred=result.deferred,
                    resolved_need_ids=tuple(item.need_id for item in result.resolutions),
                    epochs=self._epochs,
                ),
            )

    def _commit_context(self, tx: DomainTransaction, context: CaseContext) -> None:
        case_id = self._scope.case_id
        previous = {need.need_id: need for need in self._context.needs}
        refs = {
            ref
            for need in context.needs
            if need.status is ContextNeedStatus.RESOLVED and need != previous.get(need.need_id)
            for ref in need.resolution_refs
        }
        if refs:
            # Device-identity answers may cite the attested inventory instead of Evidence.
            if self._inventory is not None and self._inventory.source_ref in refs:
                tx.append_inventory(case_id, self._inventory)
                refs.remove(self._inventory.source_ref)
            missing = refs - {record.evidence_id for record in tx.evidence(case_id)}
            if missing:
                raise ContractViolation(f"UNAVAILABLE_DISCOVERY_RESOLUTION_REFS: {sorted(missing)}")
        tx.replace_context(context, self._context.revision)

    def _require_snapshot(
        self, tx: DomainTransaction, active_evidence: tuple[EvidenceRecord, ...]
    ) -> None:
        # Recheck the material used for Need sufficiency under the SQLite write lock.
        case_id = self._scope.case_id
        if tx.scope(case_id) != self._scope:
            raise ContractViolation(f"SCOPE_REVISION_CONFLICT: {case_id}")
        if tx.context(case_id) != self._context:
            raise ContractViolation(f"CONTEXT_REVISION_CONFLICT: {case_id}")
        if tx.network_view(case_id) != self._view:
            raise ContractViolation(f"NETWORK_VIEW_REVISION_CONFLICT: {case_id}")
        if tx.evidence(case_id) != active_evidence:
            raise ContractViolation(f"DISCOVERY_EVIDENCE_CHANGED: {case_id}")
