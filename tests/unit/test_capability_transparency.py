from anthill.topology.pool import TopologyPool

_CASE = "case:transparency"


def _peer_graph(ref):
    from anthill.topology.pool import AddEdge, UpsertNode

    graph = TopologyPool(case_id=_CASE)
    basis = dict(basis="observed", sources=[ref])
    for key in ("CE", "CE/192.0.2.2"):
        graph.apply(UpsertNode(id=key, type="endpoint", **basis))
    graph.apply(AddEdge(source="CE", relation="peer", target="CE/192.0.2.2", **basis))
    return graph


def test_only_observed_relations_are_presented():
    from anthill.context.topology import topology_overview

    graph = _peer_graph("E1")
    visible, _ = topology_overview(graph, lambda pin: True, False)
    assert [row["relation"] for row in visible["edges"]] == ["peer"]
    hidden, _ = topology_overview(graph, lambda pin: False, False)
    assert not hidden["edges"] and not hidden["nodes"]
