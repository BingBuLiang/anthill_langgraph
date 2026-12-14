"""SVG display preserves reported endpoints and isolated objects."""

from xml.etree.ElementTree import fromstring

from anthill.topology.pool import AddEdge, UpsertNode
from anthill.infrastructure.diagnosis_graph_svg import render_topology_svg
from anthill.topology.pool import TopologyPool
from anthill.topology.visualization import topology_svg_view


def test_svg_keeps_original_report_and_isolated_objects():
    pool = TopologyPool(case_id="case:topology")
    common = dict(sources=["obs:fixture"], basis="observed")
    for key in ("A", "B", "C"):
        pool.apply(UpsertNode(op="upsert_node", id=key, type="service", **common))
    pool.apply(AddEdge(op="add_edge", source="A", relation="depends", target="B", **common))
    before = pool.model_dump(mode="json")
    svg = render_topology_svg(topology_svg_view(pool))
    assert svg == render_topology_svg(topology_svg_view(pool))
    text = list(fromstring(svg).itertext())
    assert "depends" in text
    assert pool.model_dump(mode="json") == before
    assert "Objects without a recorded relation" in text and "service" in text


def test_svg_empty_pool():
    view = topology_svg_view(TopologyPool(case_id="case:empty"))
    assert "No topology objects were committed" in render_topology_svg(view)
