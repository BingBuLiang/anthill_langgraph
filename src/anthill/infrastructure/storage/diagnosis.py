"""Persist the caller's chosen lifecycle transitions and associated material atomically."""

from collections.abc import Callable

from anthill.contracts.case import CaseRecord
from anthill.contracts.errors import ContractViolation
from anthill.contracts.scopes import InvestigationScope
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.evidence.observations import InMemoryObservationStore
from anthill.host.budget import BudgetLedger
from anthill.infrastructure.storage.sqlite_store import DomainTransaction, SQLiteDomainStore
from anthill.network.inventory import AttestedInventory
from anthill.topology.pool import TopologyPool


def persist_initial(
    store: SQLiteDomainStore,
    case: CaseRecord,
    scope: InvestigationScope,
    view: TopologyPool,
    budget: BudgetLedger,
    stage: str,
) -> None:
    with store.transaction() as tx:
        tx.create(case)
        tx.create_scope(scope)
        tx.replace_topology(TopologyPool(case_id=case.case_id), view)
        tx.create_budget(case.case_id, stage, budget)


def _persist_material(
    tx: DomainTransaction,
    case_id: str,
    ledger: InMemoryEvidenceLedger,
    observations: InMemoryObservationStore | None = None,
) -> None:
    if observations is not None:
        for observation in observations.all_for_case(case_id):
            tx.append_observation(observation)
    for evidence in ledger.all_for_case(case_id):
        tx.append_evidence(evidence)
        for event in ledger.invalidations(evidence.evidence_id):
            tx.append_invalidation(case_id, event)


def persist_running(
    store: SQLiteDomainStore, running: CaseRecord, *, expected_revision: int,
    budget: BudgetLedger, budget_revision: int, inventory: AttestedInventory,
) -> None:
    with store.transaction() as tx:
        try:
            revision, persisted_budget = tx.budget(running.case_id, "VERIFICATION")
        except KeyError as exc:
            raise ContractViolation("DIAGNOSIS_INITIAL_BUDGET_MISSING") from exc
        if revision != budget_revision or persisted_budget != budget:
            raise ContractViolation("DIAGNOSIS_INITIAL_BUDGET_MISMATCH")
        tx.replace(running, expected_revision)
        tx.append_inventory(running.case_id, inventory)


def persist_stop(
    tx: DomainTransaction, *, successor: CaseRecord, expected_revision: int,
    ledger: InMemoryEvidenceLedger, persist_budget: Callable[[DomainTransaction], None],
) -> None:
    persist_material(tx, successor.case_id, ledger)
    persist_budget(tx)
    tx.replace(successor, expected_revision=expected_revision)
