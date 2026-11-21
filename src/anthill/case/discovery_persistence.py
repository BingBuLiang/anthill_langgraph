"""SQLite commit boundary for a single discovery pass."""

from asyncio import to_thread

from anthill.case.budget import BudgetLedger
from anthill.case.discovery import DiscoveryCommit, DiscoveryExecution, DiscoveryPass
from anthill.case.discovery_progress import DiscoveryProgress, DiscoveryProgressEvent
from anthill.case.inventory import AttestedInventory
from anthill.case.sqlite_store import DiscoveryRoundRecord, DomainTransaction, SQLiteDomainStore
from anthill.contracts.context import CaseContext, ContextNeedStatus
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
    ) -> None:
        self._store = store
        self._scope = scope
        self._context = context
        self._view = network_view
        self._inventory = inventory

    async def commit_attempt(
        self,
        execution: DiscoveryExecution,
        result: DiscoveryCommit,
        *,
        round_number: int,
        progress: DiscoveryProgress,
        evidence_before: tuple[EvidenceRecord, ...],
        budget_before: BudgetLedger,
    ) -> None:
        request = execution.admission.request
        if request is None:
            raise ContractViolation("discovery commit requires an admitted request")
        event = DiscoveryProgressEvent(
            request_id=request.request_id, round_number=round_number, progress=progress
        )
        await to_thread(
            self._commit_attempt, execution, result, event, evidence_before, budget_before
        )
        self._context = result.context
        self._view = result.network_view

    def _commit_attempt(
        self,
        execution: DiscoveryExecution,
        result: DiscoveryCommit,
        event: DiscoveryProgressEvent,
        evidence_before: tuple[EvidenceRecord, ...],
        budget_before: BudgetLedger,
    ) -> None:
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
            self._require_snapshot(tx, evidence_before)

            tx.append_observation(observation)
            for record in result.evidence:
                if record.case_id != case_id or record.observation_id != observation.observation_id:
                    raise ContractViolation(
                        f"DISCOVERY_EVIDENCE_SOURCE_MISMATCH: {record.evidence_id}"
                    )
                tx.append_evidence(record)
            registered = tx.register_relations(
                case_id,
                result.network_view.relations[len(self._view.relations) :],
                expected_revision=self._view.revision,
            )
            if registered.view != result.network_view:
                raise ContractViolation(f"NETWORK_VIEW_REVISION_CONFLICT: {case_id}")
            self._commit_context(tx, result.context)

            revision, budget = tx.budget(case_id, "DISCOVERY")
            if budget != budget_before:
                raise ContractViolation(f"BUDGET_REVISION_CONFLICT: {case_id}/DISCOVERY")
            budget.reserve(reservation, dict(execution.admission.reserved))
            budget.commit(reservation, dict(execution.committed))
            tx.replace_budget(case_id, "DISCOVERY", budget, expected_revision=revision)

            tx.append_execution(execution)
            tx.append_discovery_event(case_id, event)

    async def finish_round(
        self, result: DiscoveryPass, *, active_evidence: tuple[EvidenceRecord, ...]
    ) -> None:
        await to_thread(self._finish_round, result, active_evidence)

    def _finish_round(
        self, result: DiscoveryPass, active_evidence: tuple[EvidenceRecord, ...]
    ) -> None:
        with self._store.transaction() as tx:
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
