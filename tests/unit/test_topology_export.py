"""SVG display must not silently promote reported endpoints to bindings."""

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


def test_svg_keeps_original_report_and_separate_binding():
    pool = TopologyPool(case_id="case:topology")
    source = TopologySource(origin="OBSERVATION_DERIVED", refs=("obs:fixture",))
    left, right = (
        pool.put_node(ObjectRef(object_type="INTERFACE", identity={"device": device, "name": "eth1"}), source)
        for device in ("A", "B")
    )
    pool.put_node(OpenTopologyObject(object_type="OPEN", domain_type="service",
                                     identity={"device": "A", "local_id": "wan"}), source)
    report = pool.put_edge(NetworkRelationType.ROUTE_NEXT_HOP, left.id, RouteNextHopRef(
        kind="RIB_NEXT_HOP", observer="A", prefix="0.0.0.0/0", routing_context="default",
        next_hop="192.0.2.5", out_interface="eth1",
    ), source)
    before = pool.model_dump(mode="json")
    pending = render_topology_svg(topology_svg_view(pool))
    assert "REPORTED NEXT HOP" in pending and "REFERENCE_BINDING" not in pending
    assert pool.model_dump(mode="json") == before
    pool.put_edge(NetworkRelationType.REFERENCE_BINDING, left.id, right.id, source, resolves=report.id)
    svg = render_topology_svg(topology_svg_view(pool))
    assert svg == render_topology_svg(topology_svg_view(pool))
    text = list(fromstring(svg).itertext())
    assert "REPORTED NEXT HOP" in text and "REFERENCE_BINDING" in text
    assert "Objects without a recorded relation" in text and "service" in text
    assert any("resolves " + report.id in value for value in text)


def test_svg_empty_pool():
    view = topology_svg_view(TopologyPool(case_id="case:empty"))
    assert "No topology objects were committed" in render_topology_svg(view)
