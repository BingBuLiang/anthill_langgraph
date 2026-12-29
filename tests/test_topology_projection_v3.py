import json
from copy import deepcopy

from anthill.context.projection import model_input
from anthill.context.topology_projection import project_query, project_topology
from anthill.context.topology_selection import select_topology
from anthill.host.history import GENERAL, VERIFIER
from anthill.topology.pool import Query, TopologyPool
from anthill.topology.query import inspect_topology
from anthill.topology.query import select_topology as authorized
from anthill.topology.versions import topology_version

PROOF = {"basis": "observed", "sources": ["E1"]}


def pool():
    return TopologyPool(
        case_id="case",
        nodes={n: dict(id=n, type="device", supports=[PROOF]) for n in "ABCDEFG"},
        edges={f"e{i}": dict(id=f"e{i}", source=a, target=b, supports=[PROOF],
                            relation="attachment_toward" if i == 1 else "physical_link")
               for i, (a, b) in enumerate(["AB", "BC", "CD", "DE", "EF"], 1)},
    )


def verifier(graph, targets):
    pins = {f"{key}@{topology_version(row)}": row for key, row in graph.citation_basis().items()}
    selected, options = select_topology(
        graph, pins, VERIFIER, readable=set("ABCDEFG"), question="A", focus=set(), targets=targets,
    )
    return project_topology(selected, **options)


def test_multiple_targets_one_hop_and_hidden_support():
    graph = pool()
    graph.edges["e4"].supports[0].sources[:] = ["E2"]
    visible = authorized(graph, lambda ref, basis: ref == "E1")
    result = verifier(visible, ["B", "D", "G", "UNKNOWN"])
    assert result["root_basis"] == "hypothesis_target"
    assert [[m["id"] for m in c["members"]] for c in result["components"]] == [
        ["B", "D", "A", "C"], ["G"],
    ]
    assert "E2" not in str(result) and "e4" not in str(result)
    assert verifier(visible, ["missing"])["components"] == []


def test_aggregation_conflict_ports_and_preferred_detail():
    page = inspect_topology(pool(), Query(node="B", purpose="interfaces"))
    page["nodes"][0]["properties"] = {
        "observed_features": [dict(PROOF, value="NAT"), dict(PROOF, value="OSPF"),
                              dict(PROOF, value="OSPF", sources=["E1@2"]),
                              dict(PROOF, value="NAT", basis="inferred", note="check")],
        "ip": [dict(PROOF, value="a"), dict(PROOF, value="b")],
    }
    edge = page["edges"][0]
    edge["properties"] = {
        "source_port": {"value": "Gi1", "supports": [PROOF]},
        "target_port": {"value": "Gi2", "supports": [dict(PROOF, sources=["E2"])]},
        "source_vlan": {"value": 101, "supports": [PROOF]},
    }
    before = deepcopy(page)
    result = project_topology(dict(page, scope="case_authorized"), source="A", focus=["B"])
    assert page == before
    a, b, _ = result["components"][0]["members"]
    props = a["properties"]
    assert len(props["observed_features"]) == 3
    assert dict(PROOF, values=["NAT", "OSPF"]) in props["observed_features"]
    assert props["ip"] == before["nodes"][0]["properties"]["ip"]
    left, = a["neighbors"]["attachment_toward"]
    right, = b["neighbors"]["attachment_toward"]
    assert (left["local_port"], left["remote_port"]) == ("Gi1", "Gi2")
    assert (right["local_port"], right["remote_port"]) == ("Gi2", "Gi1")
    assert "supports" not in left and right["supports"] == [PROOF]
    assert right["properties"]["target_port"]["supports"][0]["sources"] == ["E2"]
    assert right["properties"]["source_vlan"]["value"] == 101


def test_truncated_page_and_folded_receipt_never_import_missing_facts():
    page = inspect_topology(pool(), Query(node="B", purpose="one edge", limit=1))
    assert page["truncated"]
    view = project_query(page, '{"node":"B"}', "A")
    b, a = view["components"][0]["members"]
    assert b["id"] == "B" and "supports" not in b and a["id"] == "A"
    assert "e2" not in str(view)
    action = dict(name="query_topology", status="SUCCEEDED", arguments="{}", truncated=True,
                  nodes=[{"id": "A", "version": "v1"}], edges=[{"id": "e1", "version": "v2"}])
    original = {"history_index": [{"actions": [action]}]}
    shown = model_input({"events": [], "projection": original})["projection"]
    row = shown["history_index"][0]["actions"][0]
    assert row["node_versions"] == action["nodes"] and row["edge_versions"] == action["edges"]
    assert "nodes" not in row and "edges" not in row
    assert json.loads(json.dumps(original))["history_index"][0]["actions"][0] == action


def test_general_investigation_growth_only_in_current_authorized_graph():
    graph = pool()
    pins = {f"{key}@{topology_version(row)}": row for key, row in graph.citation_basis().items()}
    handoff = next(p for p in pins if p.startswith("topology:edge:e1@"))
    report = next(p for p in pins if p.startswith("topology:node:D@"))
    selected, options = select_topology(
        graph, pins, GENERAL, focus={handoff, report, "topology:node:G@obsolete"},
        question="G cannot reach A", devices={"C"}, readable=set("ABCDEFG"),
    )
    assert [n["id"] for n in selected["nodes"]] == list("ABCD")
    assert {e["id"] for e in selected["edges"]} == {"e1", "e2", "e3"}
    assert project_topology(selected, **options)["components"][0]["root"] == "A"


def test_interface_links_resolve_owners_without_creating_device_edges():
    data = pool().model_dump()
    for name in "ABC":
        data["nodes"]["port" + name] = dict(
            id="port" + name, type="interface", supports=[PROOF],
            properties={"device": [dict(PROOF, value=name)]},
        )
    data["edges"] = {
        eid: dict(id=eid, source="port" + a, target="port" + b, relation="physical_link",
                  supports=[PROOF])
        for eid, a, b in [("e1", "A", "B"), ("e2", "B", "C")]
    }
    view = verifier(TopologyPool.model_validate(data), ["A"])
    nodes = {m["id"]: m for c in view["components"] for m in c["members"]}
    assert set(nodes) == {"A", "B", "portA", "portB"}
    assert nodes["A"]["neighbors"] == nodes["B"]["neighbors"] == {}
    assert nodes["portA"]["neighbors"]["physical_link"][0]["edge"] == "e1"
