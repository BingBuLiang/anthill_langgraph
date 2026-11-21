"""Transactional handoff of committed discovery progress to domain consumers."""

from collections.abc import Callable

from anthill.case.discovery_records import DiscoveryProgressEvent
from anthill.case.sqlite_store import DomainTransaction, SQLiteDomainStore


def consume_discovery_events(
    store: SQLiteDomainStore,
    case_id: str,
    consumer_id: str,
    apply: Callable[[DomainTransaction, DiscoveryProgressEvent], None],
    *,
    limit: int = 100,
) -> tuple[str, ...]:
    """Apply pending events and acknowledge them in the same short write transaction.

    The handler must use the supplied transaction for its effects. External calls
    cannot participate in this delivery guarantee.
    """
    if not consumer_id.strip():
        raise ValueError("discovery event consumer_id must not be blank")
    if limit < 1:
        raise ValueError("discovery event limit must be positive")
    with store.transaction() as tx:
        tx.get(case_id)
        events = tx.pending_discovery_events(case_id, consumer_id, limit=limit)
        for event in events:
            apply(tx, event)
            tx.acknowledge_discovery_event(case_id, consumer_id, event.request_id)
        return tuple(event.request_id for event in events)
