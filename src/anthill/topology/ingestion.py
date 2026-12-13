"""Ingest observation-derived structures and bind only corroborated endpoints."""

from collections.abc import Callable, Collection, Sequence

from anthill.case.records import CaseRecord
from anthill.evidence.records import EvidenceRecord
from anthill.evidence.observation_records import ObservationRecord
from anthill.topology.relations import RelationInput
from anthill.network.cli_topology import source_locator
from anthill.network.derivation import DerivationGap, relations_from_reported_context
from anthill.topology.pool import ObservedAttributes, TopologyPool
from anthill.topology.query import material_anchor


def initial_topology(
    case: CaseRecord, *, known_devices: Collection[str],
) -> tuple[TopologyPool, tuple[DerivationGap, ...]]:
    """Initialize from reported connections without converting gaps into relations."""
    derived = relations_from_reported_context(
        case_id=case.case_id, reported_context=case.task.reported_context, known_devices=known_devices,
    )
    return TopologyPool(case_id=case.case_id).ingest(derived.relations), derived.gaps


def ingest_observation(
    before: TopologyPool, observation: ObservationRecord, *, relations: Sequence[RelationInput],
    attributes: Sequence[ObservedAttributes], committed: Sequence[ObservationRecord],
    evidence: Callable[[str], EvidenceRecord | None], span_origin: Callable[[str], str | None],
    events: Sequence[dict], devices: Collection[str],
) -> TopologyPool:
    observations = {row.observation_id: row for row in committed}
    delivered = {
        f"receipt:{event['payload']['receipt_id']}": event["payload"]["observation_id"]
        for event in events if event.get("kind") == "evidence_window_delivered"
        and event["payload"].get("substantive")
    } if attributes else {}

    def locate(ref: str):
        if record := evidence(ref):
            return record.version
        if (locator := source_locator(ref)) is not None:
            root = observation if locator[0] == observation.observation_id else observations.get(locator[0])
            return material_anchor(root) if root is not None else None
        origin = delivered.get(ref, ref.removeprefix("observation:"))
        if ref.startswith("span:"):
            origin = span_origin(ref) or ref
        row = observations.get(origin)
        return material_anchor(row) if row else None

    topology = before.ingest(relations, attributes=attributes, locate=locate)
    if topology is not before:
        topology = topology.bind_corroborated_endpoints(devices, locate)
    return topology
