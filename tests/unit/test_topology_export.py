"""SVG display preserves reported endpoints and isolated objects."""

from xml.etree.ElementTree import fromstring

from anthill.network.object_ref import ObjectRef
from anthill.topology.relations import (
    NetworkRelationType,
    OpenTopologyObject,
    RouteNextHopRef,
    TopologySource,
)
from anthill.infrastructure.diagnosis_graph_svg import render_topology_svg
from anthill.topology.pool import TopologyPool
from anthill.topology.visualization import topology_svg_view


def test_svg_keeps_original_report_and_isolated_objects():
    pool = TopologyPool(case_id="case:topology")
    source = TopologySource(origin="OBSERVATION_DERIVED", refs=("obs:fixture",))
    left = pool.put_node(ObjectRef(object_type="INTERFACE", identity={"device": "A", "name": "eth1"}), source)
    pool.put_node(OpenTopologyObject(object_type="OPEN", domain_type="service",
                                     identity={"device": "A", "local_id": "wan"}), source)
    pool.put_edge(NetworkRelationType.ROUTE_NEXT_HOP, left.id, RouteNextHopRef(
        kind="RIB_NEXT_HOP", observer="A", prefix="0.0.0.0/0", routing_context="default",
        next_hop="192.0.2.5", out_interface="eth1",
    ), source)
    before = pool.model_dump(mode="json")
    svg = render_topology_svg(topology_svg_view(pool))
    assert svg == render_topology_svg(topology_svg_view(pool))
    text = list(fromstring(svg).itertext())
    assert "REPORTED NEXT HOP" in text
    assert pool.model_dump(mode="json") == before
    assert "Objects without a recorded relation" in text and "service" in text


def test_svg_empty_pool():
    view = topology_svg_view(TopologyPool(case_id="case:empty"))
    assert "No topology objects were committed" in render_topology_svg(view)
