"""Shared graph through real role dispatch and mocked provider transport."""

from collections import Counter

import pytest

from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.topology.versions import entity_ref, topology_version
from test_p2_material_visibility import READ_POLICY
from test_runtime_evaluation import GDA, HVA, WAIT, feedback_from_wire
from test_structural_assertions_k4 import (
    SCOPING, archive_raw, assert_items, graph, item, restore, structural_case,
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
            "query_topology", "assert_structure",
        }
        schema = tools["assert_structure"]
        assert set(schema["properties"]) == {"operations"}
        definitions = schema["$defs"]
        support = {"sources", "basis", "note"}
        expected = {
            "upsert_node": [support | {"id", "type", "properties"}],
            "add_edge": [support | {"source", "relation", "target", "properties"}],
            "revise": [support | {"node_id", "property", "value"}, support | {"edge_id", "properties"}],
            "retract": [{"retract_node", "property", "reason"}, {"retract_edge", "reason"}],
        }
        shapes = [shape for group in expected.values() for shape in group]
        for branch in schema["properties"]["operations"]["items"]["anyOf"]:
            shape = definitions[branch["$ref"].split("/")[-1]]
            assert shape["additionalProperties"] is False
            fields = shape["properties"]
            shapes.remove(set(fields))
        assert not shapes
        assert set(tools["query_topology"]["properties"]) == {"node", "address", "relation", "limit"}
        feedback = feedback_from_wire(ctx, wire)
        if cap == SCOPING:
            if n == 1:
                return [restore(archive_raw(store, command="display interface brief", platform="ctbench-display"))]
            if n == 2:
                pin = state["span"] = feedback[0]["result"]["material_ref"]
                return [assert_items(
                    item(pin, "A", type="device", properties={"state": "initial"}),
                    item(pin, "A/p"),
                    {"source": "A", "relation": "new_relation", "target": "A/p",
                     "basis": "observed", "sources": [pin]},
                )]
            assert [r["id"] for r in feedback[0]["result"]["operations"]] == ["A", "A/p", "e1"]
            return [("handoff", {"receiver": GDA, "content": "Inspect A."}), WAIT]
        if n == 1:
            assert state["span"] not in ctx["workbench"]["material_refs"]
        if cap == HVA:
            if n == 1:
                return [query, restore(archive_raw(store, sample="later", text="Updated state.\n",
                                                  command="display interface brief", platform="ctbench-display"))]
            if n == 2:
                assert feedback[0]["result"]["edges"][0]["id"] == "e1"
                revision = {"node_id": "A", "property": "state",
                            "value": "updated", "basis": "inferred"}
                return [assert_items(
                    {**revision, "sources": [state["span"]]},
                    {**revision, "sources": [feedback[1]["result"]["material_ref"]]},
                )]
            denied, accepted = feedback[0]["result"]["operations"]
            assert not denied["ok"] and "sources[0]" in denied["detail"]
            assert accepted["changed"] and "old" not in accepted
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
