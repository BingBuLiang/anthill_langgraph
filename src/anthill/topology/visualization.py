"""Operator view of the active open graph."""


def topology_svg_view(pool):
    nodes = {k: {"kind": n.type, "label": k, "ref": k}
             for k, n in pool.nodes.items() if not n.retracted}
    connected, relations = set(), []
    for edge in sorted(pool.edges.values(), key=lambda e: int(e.id[1:])):
        if not edge.retracted:
            connected.update((edge.source, edge.target))
            relations.append({"title": edge.id, "source": nodes[edge.source],
                              "target": nodes[edge.target], "label": edge.relation, "directed": True})
    return {"case_id": pool.case_id, "node_count": len(nodes), "relations": relations,
            "isolated": [nodes[k] for k in sorted(nodes.keys() - connected)]}
