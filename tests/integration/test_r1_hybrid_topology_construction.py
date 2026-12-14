"""Shared graph through real role dispatch and mocked provider transport."""

from collections import Counter

import pytest

from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.topology.versions import entity_ref, topology_version
from test_p2_material_visibility import READ_POLICY
from test_runtime_evaluation import GDA, HVA, WAIT, feedback_from_wire
from test_structural_assertions_k4 import (
    SCOPING, archive_raw, graph, interface, record_nodes, restore, structural_case,
)


@pytest.mark.parametrize("workbench", [True, False])
async def test_shared_graph_across_roles(tmp_path, monkeypatch, workbench):
    store = SQLiteDomainStore(tmp_path / "shared.db")
    turns = Counter()
    submitted = []
    state = {}
    query = "query_topology", {"node": "A"}

    def respond(ctx):
        cap = ctx["capability"]
        turns[cap] += 1
        n = turns[cap]
        wire = submitted[-1]
        tools = {t["function"]["name"]: t["function"]["parameters"] for t in wire["tools"]}
        assert {key for key in tools if "topology" in key or "structure" in key} == {
            "query_topology", "record_topology", "correct_topology",
        }
        support = {"sources", "basis", "note"}
        assert set(tools["record_topology"]["properties"]) == support | {"nodes", "relations"}
        assert set(tools["correct_topology"]["properties"]) == support | {
            "replace_properties", "replace_relation_properties", "retract_nodes",
            "retract_properties", "retract_relations", "reason",
        }
        shapes = {
            "nodes": {"id", "type", "properties"},
            "relations": {"source", "relation", "target", "properties"},
            "replace_properties": {"node_id", "property", "value"},
            "replace_relation_properties": {"relation_id", "properties"},
            "retract_properties": {"node_id", "property"},
        }
        for name in ("record_topology", "correct_topology"):
            schema = tools[name]
            assert schema["additionalProperties"] is False
            for key, expected in shapes.items():
                if key not in schema["properties"]:
                    continue
                shape = schema["properties"][key]["items"]
                if "$ref" in shape:
                    shape = schema["$defs"][shape["$ref"].split("/")[-1]]
                assert shape["additionalProperties"] is False
                assert set(shape["properties"]) == expected
                if name == "record_topology":
                    assert "properties" not in shape["required"]
        assert set(tools["query_topology"]["properties"]) == {"node", "address", "relation", "limit"}
        feedback = feedback_from_wire(ctx, wire)
        if cap == SCOPING:
            if n == 1:
                return [restore(archive_raw(store, command="display interface brief", platform="ctbench-display"))]
            if n == 2:
                pin = state["span"] = feedback[0]["result"]["material_ref"]
                return [record_nodes(
                    [pin], {"id": "A", "type": "device", "properties": {"state": "initial"}},
                    interface("A/p"), relations=[{"source": "A", "relation": "new_relation", "target": "A/p"}],
                )]
            result = feedback[0]["result"]
            assert result == {"status": "UPDATED", "nodes_changed": 2, "relations_changed": 1}
            assert set(graph(store).nodes) == {"A", "A/p"} and set(graph(store).edges) == {"e1"}
            return [("handoff", {"receiver": GDA, "content": "Inspect A."}), WAIT]
        if n == 1:
            assert state["span"] not in ctx["workbench"]["material_refs"]
        if cap == HVA:
            if n == 1:
                return [query, restore(archive_raw(store, sample="later", text="Updated state.\n",
                                                  command="display interface brief", platform="ctbench-display"))]
            if n == 2:
                assert feedback[0]["result"]["edges"][0]["id"] == "e1"
                revision = {"basis": "inferred", "replace_properties": [
                    {"node_id": "A", "property": "state", "value": "updated"},
                ]}
                return [
                    ("correct_topology", {**revision, "sources": [state["span"]]}),
                    ("correct_topology", {**revision, "sources": [feedback[1]["result"]["material_ref"]]}),
                ]
            denied, accepted = [entry["result"] for entry in feedback]
            assert denied["status"] == "FAILED"
            [error] = denied["errors"]
            assert (error["code"], error["path"]) == ("SOURCE_UNAVAILABLE", "sources[0]")
            assert accepted == {"status": "UPDATED", "nodes_changed": 1, "relations_changed": 0}
            return [("report", {"request_id": ctx["inbound"][0], "content": "Updated A."}), WAIT]
        if n in (1, 3):
            return [query]
        if n in (2, 4):
            result = feedback[0]["result"]
            pins = ctx["workbench"]["material_refs"]
            for kind in ("node", "edge"):
                for row in result[kind + "s"]:
                    if row.get("supports"):
                        assert f"{entity_ref(kind, row['id'])}@{topology_version(row)}" in pins
            assert result["edges"][0]["relation"] == "new_relation"
            [record] = result["nodes"][0]["properties"]["state"]
            assert record["value"] == ("initial" if n == 2 else "updated")
            if n == 2:
                return [("request", {"receiver": HVA, "content": "Check A."}), WAIT]
        return [WAIT]

    await structural_case(store, monkeypatch, respond, host_policy=READ_POLICY,
                          submitted=submitted, workbench_enabled=workbench)
    assert turns[SCOPING] == 3 and turns[GDA] >= 4 and turns[HVA] == 3
    [final] = graph(SQLiteDomainStore(store.path, read_only=True)).nodes["A"].properties["state"]
    assert final.value == "updated" and final.basis == "inferred"
