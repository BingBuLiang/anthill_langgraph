import pytest

from anthill.topology.pool import (
    AddEdge, Query, RetractEdge, RetractNode, ReviseEdge, ReviseProperty,
    TargetUnavailable, TopologyPool, UpsertNode,
)
from anthill.topology.proposals import CorrectTopology, compile_correct_topology
from anthill.topology.query import inspect_topology, select_topology


S = {"sources": ["E1"], "basis": "observed"}
T = {"sources": ["E2"], "basis": "inferred"}


def graph():
    pool = TopologyPool(case_id="case")
    pool.apply(UpsertNode(id="a", type="device", properties={"x": 1, "y": 2}, **S))
    pool.apply(UpsertNode(id="b", type="device", **S))
    pool.apply(AddEdge(source="a", target="b", relation="links", properties={"x": 1, "y": 2}, **S))
    return pool


def test_independent_edge_property_support_and_visibility():
    pool = graph()
    result = pool.apply(ReviseEdge(edge_id="e1", property="x", value=3, **T))
    assert result["old"]["value"] == 1
    edge = pool.edges["e1"]
    assert {k: v.value for k, v in edge.properties.items()} == {"x": 3, "y": 2}
    assert edge.supports[0].sources == ["E1"]
    assert edge.properties["x"].supports[0].sources == ["E2"]
    selection = select_topology(pool, lambda ref, basis: ref == "E1")
    assert {k: v.value for k, v in selection.edges["e1"].properties.items()} == {"y": 2}
    with pytest.raises(TargetUnavailable):
        pool.apply(RetractEdge(retract_edge="e1", property="x", reason="incorrect"), visible=selection)
    result = pool.apply(RetractEdge(retract_edge="e1", property="x", reason="incorrect"))
    assert result["old"]["supports"][0]["sources"] == ["E2"]
    assert {k: v.value for k, v in pool.edges["e1"].properties.items()} == {"y": 2}


def test_nodes_and_edge_roundtrip():
    pool = graph()
    assert pool.apply(ReviseProperty(node_id="a", property="x", value=4, **T))["old"][0]["value"] == 1
    assert pool.nodes["a"].properties["y"][0].value == 2
    data = pool.model_dump(mode="json")
    restored = TopologyPool.model_validate(data)
    assert restored.edges["e1"].properties["y"].supports[0].sources == ["E1"]
    assert not restored.apply(RetractNode(retract_node="a", reason="incorrect"))["ok"]
    assert restored.apply(RetractEdge(retract_edge="e1", reason="incorrect"))["ok"]
    assert restored.apply(RetractNode(retract_node="a", reason="incorrect"))["ok"]


def test_edge_registration_merges_supports_and_queries_only_visible_values():
    pool = graph()
    item = AddEdge(source="a", target="b", relation="links", properties={"x": 1, "y": 2}, **T)
    assert pool.apply(item)["id"] == "e1"
    assert not pool.apply(item)["changed"]
    assert [s.sources for s in pool.edges["e1"].properties["x"].supports] == [["E1"], ["E2"]]
    pool.apply(ReviseEdge(edge_id="e1", property="x", value="192.0.2.1", **T))
    selection = select_topology(pool, lambda ref, basis: ref == "E1")
    assert not inspect_topology(selection, Query(purpose="check", address="192.0.2.1"))["edges"]
    selection = select_topology(pool, lambda ref, basis: ref in {"E1", "E2"})
    assert inspect_topology(selection, Query(purpose="check", address="192.0.2.1"))["edges"][0]["id"] == "e1"


def test_compile_independent_edits_and_conflicts():
    action = CorrectTopology(sources=["E2"], basis="inferred", reason="incorrect",
        replace_relation_properties=[{"relation_id": "e1", "property": "x", "value": 9}],
        retract_relation_properties=[{"relation_id": "e1", "property": "y"}],
        retract_nodes=["a"])
    items = compile_correct_topology(action)
    assert all(item.error is None for item in items)
    pool = graph()
    assert pool.apply(items[0].operation)["ok"]
    assert pool.apply(items[1].operation)["ok"]
    assert pool.apply(items[2].operation)["code"] == "ACTIVE_EDGES"
    conflicting = CorrectTopology(sources=["E2"], basis="inferred", reason="incorrect",
        replace_relation_properties=[{"relation_id": "e1", "property": "x", "value": 9}],
        retract_relation_properties=[{"relation_id": "e1", "property": "x"}])
    assert all(item.error["code"] == "CONFLICTING_CORRECTIONS" for item in compile_correct_topology(conflicting))
