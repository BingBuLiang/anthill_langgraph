"""Persist the Case's initialized authorities in one SQLite transaction."""

from anthill.contracts.case import CaseRecord
from anthill.contracts.scopes import InvestigationScope
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.inventory import AttestedInventory
from anthill.topology.pool import TopologyPool


def persist_initial(
    store: SQLiteDomainStore,
    case: CaseRecord,
    scope: InvestigationScope,
    view: TopologyPool,
    inventory: AttestedInventory,
    events: list[dict],
    *, initialize=None, initialization_budget=None,
) -> None:
    with store.transaction() as tx:
        tx.create(case)
        tx.create_scope(scope)
        tx.replace_topology(TopologyPool(case_id=case.case_id), view)
        tx.append_inventory(case.case_id, inventory)
        for event in events:
            tx.record(case.case_id, **event)
        if initialize is not None:
            initialize(tx)
        elif initialization_budget is not None:
            tx.create_budget(case.case_id, "INITIALIZATION", initialization_budget)
