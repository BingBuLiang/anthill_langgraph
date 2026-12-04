"""Scope and applicability checks for exploratory network discoveries."""

from collections.abc import Callable, Collection, Sequence

from anthill.contracts.observations import ObservationRecord
from anthill.contracts.scoping_discovery import DiscoveryRecord


def visible_discoveries(
    records: Sequence[DiscoveryRecord],
    observations: Sequence[ObservationRecord],
    *,
    config_epoch: str | None,
    state_epoch: str | None,
    active_evidence: Collection[str],
    permits: Callable[[ObservationRecord], bool],
    permits_span: Callable[[str], bool],
    permits_window: Callable[[str, str], bool],
    devices: Collection[str],
    historical: bool = False,
) -> tuple[DiscoveryRecord, ...]:
    by_observation = {row.observation_id: row for row in observations}
    superseded = {row.revises for row in records if row.revises is not None}
    inactive = {
        row.ref for row in records
        if row.ref in superseded or row.withdrawn
        or (row.config_epoch, row.state_epoch) != (config_epoch, state_epoch)
        or any(
            source.ref.startswith("ev:") and source.ref not in active_evidence
            for source in row.sources
        )
    }
    allowed = tuple(
        row for row in records
        if (historical or row.ref not in inactive)
        and all(obj.identity["device"] in devices for obj in row.objects)
        and all(
            (root := by_observation.get(ref)) is not None and permits(root)
            for source in row.sources for ref in source.observation_refs
        )
        and all(
            not source.ref.startswith("span:") or permits_span(source.ref)
            for source in row.sources
        )
        and all(
            source.blob_digest is None or permits_window(
                source.observation_refs[0], source.blob_digest
            )
            for source in row.sources
        )
    )
    visible = set()
    result = []
    for row in allowed:
        dependencies = row.content.get("discovery_refs")
        if isinstance(dependencies, list) and any(ref not in visible for ref in dependencies):
            continue
        visible.add(row.ref)
        result.append(row)
    return tuple(result)
