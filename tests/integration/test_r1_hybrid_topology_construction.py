"""Agent-grounded and parser-sourced topology preserve independent provenance."""

from collections import Counter

from test_p2_material_visibility import READ_POLICY
from test_runtime_evaluation import CASE, GDA, HVA, WAIT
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

CLIENT, PEER = "CLIENT_A", "CLIENT_B"
ADDRESS = "192.0.2.10"


async def test_one_committed_topology_reaches_scoping_gda_and_hva(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "hybrid.db")
    turns = Counter()
    state = {}

    def respond(ctx):
        cap = ctx["capability"]
        turns[cap] += 1
        n = turns[cap]
        if cap == SCOPING:
            if n == 1:
                observation = archive_raw(
                    store, command="display interface brief", platform="ctbench-display",
                )
                return [restore(observation)]
            if n == 2:
                [read] = ctx["workbench"]["feedback"]
                state["span"] = read["result"]["material_ref"]
                return [assert_items(item(state["span"]))]
            [committed] = graph(store).nodes.values()
            state["node"] = committed.id
            return [("handoff", {"receiver": GDA, "content": "One local node is recorded."}), WAIT]
        assert any(row["id"] == state["node"] for row in ctx["workbench"]["topology"]["nodes"])
        assert state["span"] not in ctx["workbench"]["material_refs"]
        if cap == HVA:
            [request] = [event["message"] for event in ctx["events"]]
            assert request["content"] == "Review the structural record."
            return [("report", {"request_id": ctx["inbound"][0], "content": "No further conclusion."}), WAIT]
        if n == 1:
            return [("request", {
                "receiver": HVA, "content": "Review the structural record.",
            }), WAIT]
        return [WAIT]

    await structural_case(store, monkeypatch, respond, host_policy=READ_POLICY)
    assert turns[SCOPING] == 3 and turns[GDA] >= 2 and turns[HVA] == 1
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        topology = tx.topology(CASE)
        node = topology.nodes[state["node"]]
        assert node.object.identity == {"device": "EXAMPLE", "name": "eth0"}
        assert {source.origin.value for source in node.sources} == {"AGENT_PROPOSED"}
        assert not tx.relations(CASE)


def test_address_context_and_ambiguous_attribute_preserve_independent_sources():
    from anthill.network.object_ref import ObjectRef
    from anthill.topology.relations import RelationOrigin, TopologySource
    from anthill.topology.pool import TopologyPool
    from anthill.topology.query import TopologySelection, object_within_devices

    topology = TopologyPool(case_id="case:ambiguity")
    parser = TopologySource(origin=RelationOrigin.OBSERVATION_DERIVED, refs=("obs:parser",))
    agent = TopologySource(origin=RelationOrigin.AGENT_PROPOSED, refs=("receipt:scoping",))
    client = ObjectRef(object_type="INTERFACE", identity={"device": CLIENT, "name": "eth0"})
    peer = ObjectRef(object_type="INTERFACE", identity={"device": PEER, "name": "eth0"})
    graph = topology.ingest((), attributes=[
        (client, {"ip_addresses": [
            {"address": ADDRESS, "routing_context": "blue"},
            {"address": "::ffff:" + ADDRESS, "routing_context": "blue"},
        ]}, parser),
        (peer, {"ip_addresses": [{"address": ADDRESS, "routing_context": "red"}]}, parser),
        (peer, {"link_description": "first"}, parser),
        (peer, {"link_description": "conflicting"}, agent),
    ], locate=lambda _: None)
    assert len(graph.nodes) == 2
    disputed = graph.nodes[graph.node_id(peer)]
    assert "link_description" not in disputed.attributes
    assert set(source.origin for source in disputed.attribute_sources["link_description"]) == {
        "OBSERVATION_DERIVED", "AGENT_PROPOSED",
    }
    projection = TopologySelection((), tuple(graph.nodes.values()))
    assert len(projection.find_interface_address(ADDRESS, None, None)) == 2
    [v6] = projection.find_interface_address("::ffff:" + ADDRESS, None, "blue")
    assert v6["id"] == graph.node_id(client)
    assert v6["attributes"]["ip_addresses"] == [
        {"address": "::ffff:" + ADDRESS, "routing_context": "blue"},
    ]
    assert not projection.find_interface_address("::ffff:" + ADDRESS, None, "red")
    [red] = projection.find_interface_address(ADDRESS, None, "red")
    assert red["id"] == graph.node_id(peer)
    reported = ObjectRef(object_type="INTERFACE", identity={
        "reporter": CLIENT, "reported_device": PEER, "name": "eth0",
    })
    assert not object_within_devices(
        reported, frozenset({CLIENT}), known_devices=frozenset({CLIENT, PEER}),
    )
