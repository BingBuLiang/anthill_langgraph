"""Derive a read-only display of committed topology relations and reported endpoints."""

from anthill.contracts.relations import (
    OpenTopologyObject,
    RouteNextHopRef,
    TopologyNode,
    UnresolvedEndpoint,
)
from anthill.network.context import TopologyPool


def _object_label(node: TopologyNode) -> str:
    ref = node.object
    identity = ref.identity
    keys = sorted(identity, key=lambda key: (key != "device", key))
    return " · ".join(f"{key}={identity[key]}" for key in keys)


def _reported_endpoint(ref: UnresolvedEndpoint) -> dict:
    if isinstance(ref, RouteNextHopRef):
        kind = "REPORTED NEXT HOP"
        label = f"{ref.prefix} via {ref.next_hop or '—'} · {ref.routing_context}"
        if ref.out_interface:
            label += f" · {ref.out_interface}"
    else:
        kind = "REPORTED NEIGHBOR"
        label = f"{ref.reported_device} · {ref.reported_interface} (via {ref.local_interface})"
    return {"kind": kind, "label": label, "ref": ref.observer, "reported": True}


def topology_svg_view(pool: TopologyPool) -> dict:
    """Keep reports separate from the bindings recorded for them."""
    nodes = {}
    for ref, node in pool.nodes.items():
        obj = node.object
        kind = obj.domain_type if isinstance(obj, OpenTopologyObject) else obj.object_type.value
        nodes[ref] = {"kind": kind, "label": _object_label(node), "ref": ref}

    relations = []
    connected = set()
    for edge in sorted(pool.edges.values(), key=lambda item: (
        nodes[item.source]["label"], item.relation_label, item.id,
    )):
        connected.update(edge.node_refs)
        target = edge.target
        relations.append({
            "title": edge.id + (f" · resolves {edge.resolves}" if edge.resolves else ""),
            "source": nodes[edge.source],
            "target": nodes[target] if isinstance(target, str) else _reported_endpoint(target),
            "label": edge.relation_label,
            "directed": edge.directed,
        })
    isolated = sorted(nodes.keys() - connected, key=lambda ref: (nodes[ref]["label"], ref))
    return {
        "case_id": pool.case_id, "node_count": len(nodes), "relations": relations,
        "isolated": [nodes[ref] for ref in isolated],
    }
