"""Agent topology proposals compile to ordered graph operations."""

import json

import pytest
from pydantic import ValidationError

from anthill.topology.pool import AddEdge, RetractEdge, RetractNode, ReviseEdge, ReviseProperty, TopologyPool, UpsertNode
from anthill.topology.proposals import CorrectTopology, RecordTopology, compile_correct_topology, compile_record_topology
from anthill.topology.query import select_topology

SOURCE = {"sources": ["span:a"], "basis": "observed"}
DEVICE = {"id": "d", "type": "device"}
PORT = {"id": "p", "type": "port", "properties": {"ip": "a"}}
LINK = {"source": "d", "relation": "owns", "target": "p", "properties": {"state": "up"}}


def record(**data):
    return compile_record_topology(RecordTopology.model_validate({**SOURCE, **data}))


def correct(*items):
    return compile_correct_topology(CorrectTopology.model_validate({"corrections": list(items)}))


def test_record_compilation_and_conflicting_node_types():
    rows = record(nodes=[DEVICE, {**DEVICE, "type": "port"}, PORT], relations=[LINK])
    assert [item.error["path"] for item in rows[:2]] == ["nodes[0].type", "nodes[1].type"]
    assert rows[2].operation == UpsertNode(**PORT, **SOURCE)
    assert rows[3].operation == AddEdge(**LINK, **SOURCE)


def test_ordered_corrections_have_independent_support_and_reasons():
    rows = correct(
        {"action": "replace_property", "node_id": "p", "property": "ip", "value": None, **SOURCE},
        {"action": "replace_property", "relation_id": "e1", "property": "state", "value": "down",
         "sources": ["span:b"], "basis": "inferred", "note": "inference"},
        {"action": "retract_property", "node_id": "p", "property": "ip", "reason": "wrong"},
        {"action": "retract", "relation_id": "e1", "reason": "no link"},
        {"action": "retract", "node_id": "p", "reason": "no node"},
    )
    assert [item.path for item in rows] == ["corrections[3]", "corrections[0]", "corrections[1]", "corrections[2]", "corrections[4]"]
    assert [item.operation for item in rows] == [
        RetractEdge(retract_edge="e1", reason="no link"),
        ReviseProperty(node_id="p", property="ip", value=None, **SOURCE),
        ReviseEdge(edge_id="e1", property="state", value="down", sources=["span:b"], basis="inferred", note="inference"),
        RetractNode(retract_node="p", property="ip", reason="wrong"),
        RetractNode(retract_node="p", reason="no node"),
    ]
    pool = TopologyPool(case_id="case")
    for item in record(nodes=[DEVICE, PORT], relations=[LINK]):
        assert pool.apply(item.operation)["ok"]
    for item in (rows[1], rows[2], rows[3], rows[0], rows[4]):
        assert pool.apply(item.operation)["ok"]
    assert pool.nodes["p"].retracted and pool.edges["e1"].retracted


def test_sequential_replacements_do_not_conflict():
    rows = correct(*[{"action": "replace_property", "node_id": "p", "property": "ip", "value": value, **SOURCE}
                     for value in ("first", "second")])
    assert all(item.operation for item in rows)
    pool = TopologyPool(case_id="case")
    assert pool.apply(record(nodes=[PORT])[0].operation)["ok"]
    for item in rows:
        assert pool.apply(item.operation)["ok"]
    assert pool.nodes["p"].properties["ip"][0].value == "second"


@pytest.mark.parametrize("item,field", [
    ({}, ""),
    ({"action": "invalid"}, ""),
    ({"action": "retract", "reason": "x"}, ""),
    ({"action": "retract", "node_id": "p", "relation_id": "e1", "reason": "x"}, ""),
    ({"action": "retract", "node_id": "p", "property": "x", "reason": "x"}, ".property"),
    ({"action": "retract", "node_id": "p", "reason": "x", "sources": ["E1"]}, ".sources"),
    ({"action": "retract_property", "node_id": "p", "property": "x"}, ".reason"),
    ({"action": "replace_property", "node_id": "p", "property": "x", **SOURCE}, ".value"),
    ({"action": "replace_property", "node_id": "p", "property": "x", "value": 1, "sources": [], "basis": "observed"}, ".sources"),
    ({"action": "replace_property", "node_id": "p", "property": "x", "value": float("nan"), **SOURCE}, ".value"),
])
def test_invalid_correction_does_not_discard_siblings(item, field):
    rows = correct(item, {"action": "retract", "node_id": "p", "reason": "x"})
    assert rows[0].error and rows[0].error["path"] == "corrections[0]" + field
    assert rows[1].operation == RetractNode(retract_node="p", reason="x")


@pytest.mark.parametrize("data", [{}, {"corrections": []}, {"corrections": {}}, {"corrections": [1], "reason": "x"}])
def test_invalid_envelope(data):
    with pytest.raises(ValidationError):
        CorrectTopology.model_validate(data)


def test_record_malformed_items_preserve_paths_and_valid_siblings():
    rows = record(nodes=[DEVICE, {**PORT, "properties": []}, PORT, {**PORT, "PRIVATE_FIELD": 1}],
                  relations=[{**LINK, "properties": {"x": float("nan")}}, LINK])
    errors = [item.error for item in rows if item.error]
    assert [item["path"] for item in errors] == ["nodes[1].properties", "nodes[3]", "relations[0].properties"]
    assert "PRIVATE_FIELD" not in json.dumps(errors)
    pool = TopologyPool(case_id="case")
    for item in rows:
        if item.operation:
            assert pool.apply(item.operation)["changed"]
    assert list(pool.edges) == ["e1"]


def test_hidden_support_still_blocks_corrections():
    pool = TopologyPool(case_id="case")
    for item in record(nodes=[DEVICE, PORT], relations=[LINK]):
        assert pool.apply(item.operation)["ok"]
    for item in record(sources=["span:private"], basis="inferred",
                       nodes=[{**PORT, "properties": {"ip": "hidden"}}],
                       relations=[{**LINK, "relation": "private"}]):
        assert pool.apply(item.operation)["ok"]
    visible = select_topology(pool, lambda ref, _: ref == "span:a")
    before = pool.model_copy(deep=True)
    for item in correct(
        {"action": "retract", "relation_id": "e2", "reason": "bad"},
        {"action": "replace_property", "node_id": "p", "property": "ip", "value": "new", **SOURCE},
    ):
        with pytest.raises(ValueError, match="unavailable"):
            pool.apply(item.operation, visible=visible)
    item = correct({"action": "retract", "node_id": "d", "reason": "bad"})[0]
    assert pool.apply(item.operation, visible=visible) == {"ok": False, "code": "ACTIVE_EDGES", "edges": ["e1"]}
    assert pool == before


def test_schema_contains_public_correction_fields():
    schema = json.dumps(CorrectTopology.model_json_schema())
    for name in ("corrections", "replace_property", "retract_property", "relation_id", "sources"):
        assert name in schema
    for name in ("operations", "edge_id", "replace_properties", "retract_nodes"):
        assert name not in schema
