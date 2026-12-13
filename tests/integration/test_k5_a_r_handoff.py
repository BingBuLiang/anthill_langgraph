"""Complete topology bundles and actual generic handoff of structural knowledge."""

from collections import Counter

import pytest
from test_p2_material_visibility import READ_POLICY
from test_runtime_evaluation import GDA, HVA, WAIT
from test_structural_assertions_k4 import (
    SCOPING,
    archive_raw,
    assert_items,
    graph,
    item,
    restore,
    structural_case,
)

from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.object_ref import ObjectRef
from anthill.topology.pool import TopologyPool
from anthill.topology.relations import OpenTopologyRelation, TopologySource
from anthill.workbench.scoping import initial_handoff_refs


def test_initial_bundles_include_two_hop_relation_and_never_split():
    graph = TopologyPool(case_id="case:handoff-bundles")
    source = TopologySource(origin="LAB_DECLARED", refs=("test-inventory",))

    def add(obj):
        return graph.put_node(obj, source)

    seed = ObjectRef(object_type="DEVICE", identity={"device": "SEED"})
    refs = [add(seed).id] + [
        add(ObjectRef(object_type="DEVICE", identity={"device": f"D{i:02d}"})).id for i in range(12)
    ]

    def edge(i, j):
        return graph.put_edge(
            "OPEN",
            refs[i],
            refs[j],
            source,
            open_semantics=OpenTopologyRelation(label="disclosed_dependency"),
        ).id

    chain = [edge(i, i + 1) for i in range(8)]
    disconnected = edge(10, 11)
    all_refs = graph.nodes.keys() | graph.edges.keys()

    def select(current):
        return initial_handoff_refs(graph, all_refs, current, (seed,), ("SEED",), (), chain, ())

    result = select(all_refs)
    assert len(result) == 16
    assert chain[1] in result and chain[6] in result  # indirect relations are eligible
    assert chain[7] not in result and disconnected not in result
    assert all(
        {graph.edges[r].source, graph.edges[r].target} <= set(result)
        for r in result
        if r in graph.edges
    )
    for missing in (chain[0], refs[1]):
        blocked = select(all_refs - {missing})
        assert chain[0] not in blocked and missing not in blocked
    assert select(set(reversed(sorted(all_refs)))) == result



@pytest.mark.parametrize("recipient", [GDA, HVA])
async def test_committed_topology_survives_handoff_without_private_receipts(
    tmp_path, monkeypatch, recipient,
):
    store = SQLiteDomainStore(tmp_path / "handoff-structure.db")
    calls = Counter()
    refs = {}

    def respond(ctx):
        cap = ctx["capability"]
        calls[cap] += 1
        step = calls[cap]
        if cap == SCOPING and step == 1:
            observation = archive_raw(
                store, command="display interface brief", platform="ctbench-display",
            )
            return [restore(observation)]
        if cap == SCOPING and step == 2:
            [read] = ctx["workbench"]["feedback"]
            refs["raw"] = read["result"]["material_ref"]
            return [assert_items(item(refs["raw"]))]
        if cap == SCOPING and step == 3:
            [node] = graph(store).nodes.values()
            refs["node"] = node.id
            return [("handoff", {"receiver": recipient, "content": "Continue structural review."}),
                    WAIT]
        assert cap == recipient
        if step == 1:
            [notice] = [e["message"] for e in ctx["events"]]
            assert notice["primitive"] == "HANDOFF" and notice["receiver"] == ctx["instance_handle"]
            assert not ctx["workbench"]["feedback"]
            assert refs["raw"] not in ctx["workbench"]["material_refs"]
            assert any(row["id"] == refs["node"] for row in ctx["workbench"]["topology"]["nodes"])
        return [WAIT]

    await structural_case(store, monkeypatch, respond, host_policy=READ_POLICY)
    assert calls[SCOPING] == 3 and calls[recipient] >= 1
