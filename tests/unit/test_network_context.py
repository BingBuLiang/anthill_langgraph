"""Current topology identity, ownership, source, and update invariants."""

from datetime import UTC, datetime, timedelta

import pytest

from anthill.network.object_ref import ObjectRef
from anthill.network.read_types import ObjectType
from anthill.contracts.errors import ContractViolation
from anthill.evidence.records import VersionAnchor
from anthill.topology.relations import (
    NetworkRelationType,
    RelationInput,
    RelationOrigin,
    TopologySource,
)
from anthill.topology.pool import TopologyPool, canonical_object, update_attributes

CASE = "case:topology"
NOW = datetime(2026, 11, 26, tzinfo=UTC)
OBSERVED = TopologySource(origin=RelationOrigin.OBSERVATION_DERIVED, refs=("ev:observed",))
AGENT = TopologySource(origin=RelationOrigin.AGENT_PROPOSED, refs=("receipt:actual",))


def port(device, name="eth1"):
    return ObjectRef(object_type=ObjectType.INTERFACE, identity={"device": device, "name": name})


def link(source, target, material=OBSERVED, *, case_id=CASE):
    return RelationInput(
        case_id=case_id, relation_type=NetworkRelationType.PHYSICAL_LINK,
        source_object=source, target_object=target, material=material,
    )


def test_isolated_nodes_do_not_create_connections():
    graph = TopologyPool(case_id=CASE)
    for device in ("A", "B"):
        graph.put_node(port(device), OBSERVED)
    assert len(graph.nodes) == 2
    assert not graph.edges


def test_parser_and_agent_share_the_same_undirected_edge():
    left, right = port("A"), port("B")
    graph = TopologyPool(case_id=CASE).ingest((link(left, right),))
    [ref] = graph.edges
    edge = graph.put_edge(
        NetworkRelationType.PHYSICAL_LINK, graph.node_id(right), graph.node_id(left), AGENT,
    )
    assert edge.id == ref
    assert len(graph.nodes) == 2 and len(graph.edges) == 1
    assert set(edge.sources[0].refs + edge.sources[1].refs) == {"ev:observed", "receipt:actual"}
    assert graph.ingest((link(right, left),)) == graph
    assert graph.put_edge(edge.relation_type, edge.target, edge.source, AGENT) == edge


def test_directed_reports_and_physical_edge_keep_distinct_semantics():
    graph = TopologyPool(case_id=CASE).ingest((link(port("A"), port("B")),))
    left, right = graph.node_id(port("A")), graph.node_id(port("B"))
    outgoing = graph.put_edge(NetworkRelationType.NEIGHBOR_REPORTED, left, right, AGENT)
    incoming = graph.put_edge(NetworkRelationType.NEIGHBOR_REPORTED, right, left, AGENT)
    assert outgoing.source == incoming.target == left
    assert incoming.source == outgoing.target == right
    assert len(graph.edges) == 3


def test_graph_keeps_namespace_boundaries_and_rejects_incomplete_identities():
    graph = TopologyPool(case_id=CASE)
    refs = (
        port("A"), port("B"),
        ObjectRef(object_type=ObjectType.VLAN, identity={"device": "A", "vlan_id": "120"}),
        ObjectRef(object_type=ObjectType.VLAN, identity={"device": "B", "vlan_id": "120"}),
        *(
            ObjectRef(object_type=ObjectType.BGP_PEER, identity={
                "device": "A", "vrf": vrf, "afi_safi": "ipv4", "peer": "192.0.2.1",
            })
            for vrf in ("blue", "green")
        ),
    )
    assert len({graph.put_node(canonical_object(ref), OBSERVED).id for ref in refs}) == len(refs)
    with pytest.raises(ContractViolation, match="missing object identity"):
        canonical_object(ObjectRef(object_type=ObjectType.INTERFACE, identity={"device": "A"}))
    assert len(graph.nodes) == len(refs)


def test_graph_rejects_foreign_case_and_missing_endpoints():
    graph = TopologyPool(case_id=CASE)
    with pytest.raises(ContractViolation, match="TOPOLOGY_CASE_MISMATCH"):
        graph.ingest((link(port("A"), port("B"), case_id="case:foreign"),))
    with pytest.raises(ContractViolation, match="TOPOLOGY_ENDPOINT_UNAVAILABLE"):
        graph.put_edge(NetworkRelationType.PHYSICAL_LINK, "missing", "also-missing", OBSERVED)
    assert not graph.nodes and not graph.edges


def test_current_attribute_changes_follow_observation_time():
    graph = TopologyPool(case_id=CASE).ingest((link(port("A"), port("B")),))
    node = graph.nodes[graph.node_id(port("A"))]
    old, new, concurrent = [
        TopologySource(origin=RelationOrigin.AGENT_PROPOSED, refs=(f"ev:{name}",))
        for name in ("old", "new", "uncertain")
    ]
    anchors = {
        ref: VersionAnchor(config_epoch="C", state_epoch="S", observed_at=NOW + timedelta(seconds=seconds))
        for ref, seconds in (("ev:old", 1), ("ev:new", 2), ("ev:uncertain", 2))
    }

    attrs, sources, conflicts = update_attributes(
        node, {"oper_status": ("UP", old), "description": ("uplink", old)}, anchors.get,
    )
    assert not conflicts
    node = node.model_copy(update={"attributes": attrs, "attribute_sources": sources})
    attrs, sources, conflicts = update_attributes(node, {"oper_status": ("DOWN", new)}, anchors.get)
    assert not conflicts
    assert attrs == {"oper_status": "DOWN", "description": "uplink"}
    assert sources == {"oper_status": (new,), "description": (old,)}
    node = node.model_copy(update={"attributes": attrs, "attribute_sources": sources})
    assert update_attributes(node, {"oper_status": ("UP", old)}, anchors.get) == (attrs, sources, ())
    attrs, sources, conflicts = update_attributes(node, {"oper_status": ("UP", concurrent)}, anchors.get)
    assert attrs == {"description": "uplink"}
    assert set(sources["oper_status"]) == {new, concurrent}
    assert conflicts == ("oper_status",)
    assert len(graph.edges) == 1
