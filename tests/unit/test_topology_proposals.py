"""Compare proposals to the existing graph operations, including rejected edits."""

import json

import pytest
from pydantic import ValidationError

from anthill.topology.pool import (
    AddEdge,
    RetractEdge,
    RetractNode,
    ReviseEdge,
    ReviseProperty,
    TopologyPool,
    UpsertNode,
)
from anthill.topology.proposals import (
    CorrectTopology,
    RecordTopology,
    compile_correct_topology,
    compile_record_topology,
)
from anthill.topology.query import select_topology

SOURCE = {"sources": ["span:a"], "basis": "observed"}
DEVICE = {"id": "d", "type": "device"}
PORT = {"id": "p", "type": "port", "properties": {"ip": "a", "labels": [None, True]}}
LINK = {"source": "d", "relation": "owns", "target": "p"}
IP = {"node_id": "p", "property": "ip"}


def record(**data):
    return compile_record_topology(RecordTopology.model_validate({**SOURCE, **data}))


def correct(**data):
    return compile_correct_topology(CorrectTopology.model_validate(data))


def test_compiled_operations_match_graph_and_audit_history_step_by_step():
    pool = TopologyPool(case_id="case")
    direct = TopologyPool(case_id="case")

    def compare(items, *expected):
        assert [item.operation for item in items] == list(expected)
        results = [pool.apply(item.operation) for item in items]
        assert results == [direct.apply(op) for op in expected]
        assert pool == direct
        return results

    link = {**LINK, "properties": {"color": "blue", "state": "up"}}
    proposal = RecordTopology.model_validate({
        "relations": [link], "nodes": [DEVICE, PORT], "sources": ["obs:a"], "basis": "observed",
    })
    items = compile_record_topology(proposal, sources=["span:a"])
    assert proposal.sources == ["obs:a"]
    assert [row.path for row in items] == ["nodes[0]", "nodes[1]", "relations[0]"]
    original = (UpsertNode(**DEVICE, **SOURCE), UpsertNode(**PORT, **SOURCE),
                AddEdge(**link, **SOURCE))
    assert [row["id"] for row in compare(items, *original)] == ["d", "p", "e1"]
    assert not any(row["changed"] for row in compare(items, *original))

    other = {"sources": ["span:b"], "basis": "observed"}
    second = {**PORT, "properties": {"ip": "b"}}
    compare(record(**other, nodes=[PORT, second], relations=[link]),
            UpsertNode(**PORT, **other), UpsertNode(**second, **other), AddEdge(**link, **other))
    values = pool.nodes["p"].properties["ip"]
    assert [row.value for row in values] == ["a", "b"]
    assert values[0].sources == pool.edges["e1"].supports[0].sources == ["span:a", "span:b"]

    support = {"sources": ["span:c"], "basis": "inferred", "note": "updated"}
    props = {"state": "down"}
    proposal = CorrectTopology.model_validate({
        **support, "sources": ["obs:c"], "replace_properties": [{**IP, "value": None}],
        "replace_relation_properties": [{"relation_id": "e1", "property": "state", "value": "down"}],
    })
    results = compare(compile_correct_topology(proposal, sources=["span:c"]),
                      ReviseProperty(**IP, value=None, **support),
                      ReviseEdge(edge_id="e1", property="state", value="down", **support))
    assert results[0]["old"] == [row.model_dump() for row in values]
    assert [v.value for v in pool.nodes["p"].properties["ip"]] == [None]
    assert {k: v.value for k, v in pool.edges["e1"].properties.items()} == {"color": "blue", **props}

    why = "misidentified"
    withdraw = RetractNode(retract_node="p", reason=why)
    [failure] = compare(correct(reason=why, retract_nodes=["p"]), withdraw)
    assert failure == {"ok": False, "code": "ACTIVE_EDGES", "edges": ["e1"]}
    assert not pool.edges["e1"].retracted and not pool.nodes["p"].retracted
    compare(correct(reason=why, retract_properties=[IP]),
            RetractNode(retract_node="p", property="ip", reason=why))
    assert set(pool.nodes["p"].properties) == {"labels"}
    compare(correct(reason=why, retract_nodes=["p"], retract_relations=["e1"]),
            RetractEdge(retract_edge="e1", reason=why), withdraw)
    assert pool.nodes["p"].retracted and pool.edges["e1"].retracted
    assert pool.nodes["p"].reason == pool.edges["e1"].reason == why


@pytest.mark.parametrize("model,data", [
    (RecordTopology, SOURCE),
    (RecordTopology, {**SOURCE, "nodes": DEVICE}),
    (RecordTopology, {**SOURCE, "nodes": [DEVICE], "sources": []}),
    (RecordTopology, {**SOURCE, "nodes": [DEVICE], "operations": []}),
    (CorrectTopology, {}),
    (CorrectTopology, {"retract_nodes": ["d"], "reason": " "}),
    (CorrectTopology, {"retract_relations": ["e1"]}),
    (CorrectTopology, {"replace_properties": [{**IP, "value": 1}], "basis": "inferred"}),
    (CorrectTopology, {"replace_properties": [{**IP, "value": 1}], "sources": ["span:a"]}),
    (CorrectTopology, {**SOURCE, "replace_properties": [IP], "retract_nodes": ["d"]}),
])
def test_invalid_envelope_rejected_before_any_compilation(model, data):
    with pytest.raises(ValidationError):
        model.model_validate(data)


def test_schema_exposes_only_public_inputs_and_simple_record_forms():
    for model in (RecordTopology, CorrectTopology):
        schema = json.dumps(model.model_json_schema())
        for name in ("operations", "UpsertNode", "AddEdge", "ReviseEdge", "ReviseProperty",
                     "RetractNode", "RetractEdge", "edge_id"):
            assert name not in schema
    [node] = record(nodes=[DEVICE])
    [link] = record(relations=[LINK])
    assert isinstance(node.operation, UpsertNode) and node.operation.properties == {}
    assert isinstance(link.operation, AddEdge) and link.operation.properties == {}


def test_malformed_items_preserve_original_paths_and_independent_siblings():
    bad = "PRIVATE_FIELD"
    items = record(nodes=[DEVICE, {**PORT, "properties": []}, PORT, {**PORT, bad: 1}],
                   relations=[{**LINK, "properties": {"nested": [float("nan")]}}, LINK])
    errors = [item.error for item in items if item.error]
    assert [error["path"] for error in errors] == [
        "nodes[1].properties", "nodes[3]", "relations[0].properties",
    ]
    assert bad not in json.dumps(errors)
    assert all(error["detail"] and error["guidance"] for error in errors)
    pool = TopologyPool(case_id="case")
    for item in items:
        if item.operation is not None:
            assert pool.apply(item.operation)["changed"]
    assert list(pool.edges) == ["e1"]
    edits = correct(reason="bad", retract_properties=[{"node_id": "p"}, {**IP, "property": None}],
                    retract_nodes=[" "], retract_relations=["e1"])
    assert [row.error["path"] for row in edits if row.error] == [
        "retract_properties[0].property", "retract_properties[1].property", "retract_nodes[0]",
    ]
    assert [row.operation for row in edits if row.operation] == [
        RetractEdge(retract_edge="e1", reason="bad"),
    ]


def test_all_conflicting_edits_are_rejected_without_selecting_a_winner():
    items = record(nodes=[DEVICE, {**DEVICE, "type": "port"}, PORT])
    assert [row.error["path"] for row in items if row.error] == ["nodes[0].type", "nodes[1].type"]
    assert isinstance(items[2].operation, UpsertNode)
    edits = correct(
        **SOURCE, reason="bad", retract_nodes=["d"], retract_properties=[IP],
        replace_properties=[{**IP, "value": 0}, {"node_id": "d", "property": "x", "value": 1}],
        replace_relation_properties=[{"relation_id": "e1", "property": "x", "value": 1}],
        retract_relations=["e1", "e2"],
    )
    assert [item.path for item in edits if item.operation] == ["retract_relations[1]"]
    assert all(item.error and item.error["code"] == "CONFLICTING_CORRECTIONS"
               for item in edits if not item.operation)
    relations = correct(**SOURCE, replace_relation_properties=[
        {"relation_id": "e1", "property": "x", "value": value} for value in (1, 2, 1)
    ])
    assert all(row.error and not row.operation for row in relations)
    for value, conflict in [(1.0, False), (True, True), (None, True)]:
        rows = correct(**SOURCE, replace_properties=[{**IP, "value": 1}, {**IP, "value": value}])
        assert [bool(row.error) for row in rows] == [conflict, conflict]


def test_hidden_support_prevents_replacement_and_hidden_edges_still_block_retraction():
    pool = TopologyPool(case_id="case")
    for item in record(nodes=[DEVICE, PORT], relations=[LINK]):
        assert item.operation and pool.apply(item.operation)["ok"]
    for item in record(sources=["span:private"], basis="inferred",
                       nodes=[{**PORT, "properties": {"ip": "hidden"}}],
                       relations=[{**LINK, "relation": "private"}]):
        assert item.operation and pool.apply(item.operation)["ok"]
    visible = select_topology(pool, lambda ref, _: ref == "span:a")
    before = pool.model_copy(deep=True)
    for item in correct(**SOURCE, reason="bad", retract_relations=["e2"],
                        replace_properties=[{**IP, "value": "new"}]):
        assert item.operation
        with pytest.raises(ValueError, match="unavailable"):
            pool.apply(item.operation, visible=visible)
    [item] = correct(reason="bad", retract_nodes=["d"])
    assert item.operation
    assert pool.apply(item.operation, visible=visible) == {
        "ok": False, "code": "ACTIVE_EDGES", "edges": ["e1"],
    }
    assert pool == before
