"""Retained structural authority rules, independent of the deleted Scoping DSL."""

from datetime import UTC, datetime, timedelta

import pytest

from anthill.network.object_ref import ObjectRef
from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.evidence.records import Coverage, EvidenceRecord, VersionAnchor
from anthill.network.reads import ReadRequest
from anthill.evidence.observation_records import ObservationRecord
from anthill.topology.relations import NetworkRelationType, RelationOrigin, TopologySource
from anthill.topology.updates import DirectedRemovals
from anthill.topology.pool import TopologyPool
from anthill.topology.removals import stage_topology_removals


@pytest.mark.parametrize("target_kind", ["edge", "node"])
def test_topology_removal_needs_complete_newer_current_material_and_visibility(target_kind):
    graph = TopologyPool(case_id="case:geometry")
    now = datetime.now(UTC)
    observed, evidence = {}, {}

    def source(label, age, *, truncated=False):
        req = ReadRequest(
            case_id=graph.case_id, request_id=f"request:{label}", device="EXAMPLE",
            operation="READ_DEVICE_CONFIG", args={"section": "all"},
        )
        observation = ObservationRecord(
            case_id=graph.case_id, observation_id=f"obs:{label}", request_id=req.request_id,
            request=req, device=req.device, operation=req.operation,
            status="SUCCEEDED", collected_at=now - timedelta(seconds=age), truncated=truncated,
            payload={"config_epoch": "config", "state_epoch": "state",
                     "command": "show running-config", "completeness": "COMPLETE"},
        )
        observed[observation.observation_id] = observation
        ref = f"ev:{label}"
        evidence[ref] = EvidenceRecord(
            case_id=graph.case_id, evidence_id=ref, observation_id=observation.observation_id,
            subject_key="linked port", origin="OBSERVED_STATE", fact={"linked": label == "older"},
            coverage=Coverage(domain="port", completeness="PARTIAL" if truncated else "COMPLETE",
                              negative_proof="OPEN_WORLD"),
            version=VersionAnchor(observed_at=observation.collected_at,
                                  config_epoch="config", state_epoch="state"),
            parser_version="fixture",
        )
        return ref

    old, incomplete, fresh = source("older", 3), source("incomplete", 2, truncated=True), source("fresh", 1)
    original = TopologySource(origin=RelationOrigin.OBSERVATION_DERIVED, refs=(old,))
    first = graph.put_node(ObjectRef(
        object_type="INTERFACE", identity={"device": "EXAMPLE", "name": "first"},
    ), original)
    second = graph.put_node(ObjectRef(
        object_type="INTERFACE", identity={"device": "EXAMPLE", "name": "second"},
    ), original)
    edge = graph.put_edge(NetworkRelationType.PHYSICAL_LINK, first.id, second.id, original)
    selected = edge.id if target_kind == "edge" else first.id

    def stage(ref, visible):
        candidate = graph.model_copy(deep=True)
        update = DirectedRemovals(removals=({
            "ref": selected, "reason": "The current sample explicitly reports this port disconnected.",
            "basis_refs": [ref],
        },))
        receipt, _, _ = stage_topology_removals(
            graph, candidate, update, visible_refs=visible,
            devices=frozenset({"EXAMPLE"}), known_devices={"EXAMPLE"},
            evidence=evidence, observed=observed,
            resolve=lambda refs, _: {key: (evidence[key].observation_id,) for key in refs},
            topology_sources=None, stdout_coverage=None,
        )
        return candidate, receipt

    visible = {first.id, second.id, edge.id}
    with pytest.raises(ContractViolation, match="REQUIRES_CURRENT_MATERIAL"):
        stage(old, visible)
    with pytest.raises(ContractViolation, match="REQUIRES_COMPLETE_MATERIAL"):
        stage(incomplete, visible)
    if target_kind == "node":
        with pytest.raises(PermissionDenied, match="REMOVAL_OUTSIDE_SCOPE"):
            stage(fresh, {first.id, second.id})
    assert edge.id in graph.edges and first.id in graph.nodes
    if target_kind == "node":
        newer = source("independent", 0)
        graph.edges[edge.id] = edge.model_copy(update={
            "sources": (TopologySource(origin=RelationOrigin.OBSERVATION_DERIVED, refs=(newer,)),)
        })
        with pytest.raises(ContractViolation, match="INDEPENDENT_EDGE"):
            stage(fresh, visible)
        assert graph.edges[edge.id].sources[0].refs == (newer,)
        graph.edges[edge.id] = edge
    result, receipt = stage(fresh, visible)
    assert not result.edges and second.id in result.nodes
    assert (first.id in result.nodes) == (target_kind == "edge")
    assert set(receipt["removed_refs"]) == {edge.id, selected}
