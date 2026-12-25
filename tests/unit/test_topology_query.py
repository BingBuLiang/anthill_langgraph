"""Frozen open graph behavior, independent of the network adapter."""
import pytest

from anthill.topology.pool import TopologyPool, Query, operation, canonical
from anthill.topology.query import inspect_topology, select_topology

BASE = {"sources": ["span:a"], "basis": "observed"}


def write(graph, op, **fields):
    if op == "retract":
        for key in ("node", "edge"):
            if key + "_id" in fields:
                fields["retract_" + key] = fields.pop(key + "_id")
    return graph.apply(operation.validate_python({
        **(BASE if op != "retract" else {}), **fields,
    }))


def node(graph, name, **props):
    return write(graph, "upsert_node", id=name, type="virtual circuit", properties=props)


def edge(graph, a="x", b="y", **props):
    return write(graph, "add_edge", source=a, relation="new protocol", target=b, properties=props)


@pytest.fixture
def graph():
    g = TopologyPool(case_id="case:test")
    for name in "xyz":
        node(g, name)
    return g


@pytest.mark.parametrize("field", ["node", "address", "relation"])
def test_query_optional_filters_must_be_omitted_not_null(field):
    assert field not in Query.model_json_schema()["required"]
    assert Query.model_validate({"purpose": "check"})
    with pytest.raises(ValueError):
        Query.model_validate({"purpose": "check", field: None})


def test_parallel_edges_canonical_json_and_source_groups(graph):
    first = edge(graph, prefix="default", vrf="blue", data=[1, {"a": None, "b": False}])
    assert first["id"] == "e1"
    assert not edge(graph, data=[1.0, {"b": False, "a": None}], vrf="blue", prefix="default")["changed"]
    for basis, note in [("observed", ""), ("inferred", None), ("observed", "alternate")]:
        result = write(graph, "add_edge", source="x", relation="new protocol", target="y",
                       properties={k: v.value for k, v in graph.edges["e1"].properties.items()},
                       sources=["span:b", "span:b"], basis=basis, note=note)
        assert result["id"] == "e1"
    groups = graph.edges["e1"].supports
    assert len(groups) == 3 and groups[0].sources == ["span:a", "span:b"]
    for i, props in enumerate([{}, {"prefix": "p"}, {"prefix": "q"}, {"prefix": "p", "vrf": "blue"},
                               {"prefix": "p", "vrf": "red"}, {"prefix": "p", "vrf": "red", "tag": None}], 2):
        assert edge(graph, **props)["id"] == f"e{i}"
    assert edge(graph, "y", "x")["id"] == "e8"
    assert write(graph, "revise", edge_id="e4", property="prefix", value="p")["existing_id"] == "e3"
    assert graph.edges["e1"].supports == groups
    revised = write(graph, "revise", edge_id="e1", property="prefix", value="changed")
    assert revised["id"] == "e1" and len(revised["old"]["supports"]) == 3
    assert graph.edges["e1"].properties["prefix"].value == "changed"
    assert graph.edges["e1"].supports == groups
    assert edge(graph, prefix="changed", vrf="blue", data=[1, {"a": None, "b": False}])["id"] == "e1"


@pytest.mark.parametrize("bad", [float("inf"), float("nan"), {1: 2}, (1,), {1}, object()])
def test_reject_non_json_without_partial_write(graph, bad):
    with pytest.raises(ValueError):
        node(graph, "x", other="valid", bad=bad)
    assert not graph.nodes["x"].properties
    assert canonical([True, False]) != canonical([1, 0])
    assert canonical([1, 2]) != canonical([2, 1])


def test_node_revisions_and_visibility(graph):
    node(graph, "x", state=True, untouched=1)
    node(graph, "x", state=1)
    write(graph, "upsert_node", id="x", type="virtual circuit", properties={"state": 1.0},
          sources=["span:b"], note="")
    write(graph, "upsert_node", id="x", type="virtual circuit", properties={"state": 1},
          sources=["span:c"], basis="inferred")
    item = graph.nodes["x"]
    states = item.properties["state"]
    assert len(states) == 3 and states[1].sources == ["span:a", "span:b"]
    visible = select_topology(graph, lambda ref, _: ref != "span:b")
    assert visible.nodes["x"].supports[0].basis == "inferred"
    assert visible.nodes["x"].properties["state"] == [states[0], states[2]]
    assert "span:b" not in str(inspect_topology(visible, Query(purpose="Check links.")))
    assert not select_topology(graph, lambda ref, _: False).nodes
    result = write(graph, "revise", node_id="x", property="state", value=None)
    assert len(result["old"]) == 3 and graph.nodes["x"].supports == item.supports
    assert graph.nodes["x"].properties["untouched"] == item.properties["untouched"]
    [row] = inspect_topology(graph, Query(purpose="Check links.", node="x"))["nodes"][0]["properties"]["state"]
    assert row["value"] is None
    assert write(graph, "retract", node_id="x", property="state", reason="removed")["old"][0]["value"] is None
    assert set(graph.nodes["x"].properties) == {"untouched"}
    with pytest.raises(ValueError):
        write(graph, "revise", node_id="x", property="missing", value=1)


def test_retract_recreate_and_missing_endpoint(graph):
    node(graph, "x", foo=1)
    assert edge(graph, b="absent")["missing"] == ["absent"]
    edge(graph)
    assert write(graph, "retract", node_id="x", reason="busy")["edges"] == ["e1"]
    assert write(graph, "retract", edge_id="e1", reason="wrong")["old"]["source"] == "x"
    assert not write(graph, "retract", edge_id="e1", reason="changed")["changed"]
    assert graph.edges["e1"].reason == "wrong"
    with pytest.raises(ValueError):
        write(graph, "revise", edge_id="e1", properties={})
    write(graph, "retract", node_id="x", reason="wrong")
    assert not write(graph, "retract", node_id="x", reason="again")["changed"]
    assert graph.nodes["x"].reason == "wrong"
    assert edge(graph)["missing"] == ["x"]
    conflict = write(graph, "upsert_node", id="x", type="different")
    assert not conflict["ok"] and conflict["existing_type"] == "virtual circuit"
    assert graph.nodes["x"].retracted
    node(graph, "x")
    assert not graph.nodes["x"].properties and graph.edges["e1"].retracted
    assert edge(graph)["id"] == "e2"


def test_exact_address_and_filters(graph):
    for vrf in ("blue", "red"):
        node(graph, vrf+"/port", ips=["192.0.2.1/24", {"secondary": "2001:db8::1"}])
    assert not graph.edges
    for address in ("192.0.2.1", "2001:0db8::1"):
        result = inspect_topology(graph, Query(purpose="Check links.", address=address))
        assert [n["id"] for n in result["nodes"]] == ["blue/port", "red/port"]
    assert not inspect_topology(graph, Query(purpose="Check links.", address="192.0.2.2"))["nodes"]
    for i in range(12):
        edge(graph, index=i, ip="192.0.2.1")
    edge(graph, "y", "z")
    result = inspect_topology(graph, Query(purpose="Check links.", node="x", relation="new protocol", address="192.0.2.1", limit=1))
    assert result["truncated"] and len(result["edges"]) == 1
    assert result["nodes"][1] == {"id": "y", "type": "virtual circuit"}
    assert [e["id"] for e in inspect_topology(graph, Query(purpose="Check links.", node="x"))["edges"]] == [f"e{i}" for i in range(1,13)]
    assert not inspect_topology(graph, Query(purpose="Check links.", node="x", relation="new"))["nodes"]
    assert Query(purpose="Check links.").limit == 50 and Query(purpose="Check links.", limit=200).limit == 200
    for bad in ({"limit": True}, {"limit": 201}, {"limit": 0}, {"address": "192.0.2.1/24"}, {"cursor": 2}):
        with pytest.raises(ValueError):
            Query(purpose="Check links.", **bad)


def test_unambiguous_explicit_targets_and_no_resurrection(graph):
    node(graph, "x", state=1)
    edge(graph)
    for fields in (
        dict(retract_node="x", property=None, reason="ambiguous"),
        dict(retract_node="x", edge_id="e1", reason="ambiguous"),
        dict(node_id="x", edge_id="e1", property="state", value=0),
        dict(edge_id="e1", properties={}, relation="other"),
        dict(retract_edge="e1", reason=" "),
    ):
        with pytest.raises(ValueError):
            operation.validate_python({**({} if "reason" in fields else BASE), **fields})
    assert inspect_topology(graph, Query(purpose="Check links."))["edges"]
    write(graph, "retract", edge_id="e1", reason="wrong")
    write(graph, "retract", node_id="x", reason="wrong")
    assert inspect_topology(graph, Query(purpose="Check links.", node="x")) == {"nodes": [], "edges": [], "truncated": False}


def test_query_limit_error_reports_both_bounds():
    from anthill.host.validation import validation_detail
    from pydantic import ValidationError

    with pytest.raises(ValidationError) as exc:
        Query(purpose="Check links.", limit=201)
    [issue] = validation_detail(exc.value, Query.model_json_schema(), redact_unknown=True)
    assert issue["field_path"] == "limit" and "1 to 200" in issue["message"]


def test_conflicting_type_does_not_disclose_hidden_node(graph):
    hidden = select_topology(graph, lambda *_: False)
    change = operation.validate_python({**BASE, "id": "x", "type": "other"})
    with pytest.raises(ValueError, match="^Node unavailable$"):
        graph.apply(change, visible=hidden)
