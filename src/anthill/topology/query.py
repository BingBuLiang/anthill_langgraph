"""Current authorized graph and deterministic one-hop queries."""

from ipaddress import ip_address, ip_interface
from urllib.parse import unquote

from anthill.evidence.capture import is_configuration_source
from anthill.evidence.sources import bounded_lookup
from anthill.host.policy import authorized_stdout
from anthill.topology.pool import Query, TopologyPool, content
from anthill.topology.versions import entity_ref, topology_version


def select_topology(topology, allowed):
    """Each support is conjunctive. Independent supports survive separately."""
    def visible(row):
        return all(allowed(ref, row.basis) for ref in row.sources)

    nodes, edges = {}, {}
    for key, node in topology.nodes.items():
        if node.retracted:
            continue
        supports = list(filter(visible, node.supports))
        if not supports:
            continue
        properties = {k: records for k, values in node.properties.items()
                      if (records := list(filter(visible, values)))}
        nodes[key] = node.model_copy(update={"supports": supports, "properties": properties})
    for key, edge in topology.edges.items():
        if edge.retracted or edge.source not in nodes or edge.target not in nodes:
            continue
        if supports := list(filter(visible, edge.supports)):
            properties = {k: prop.model_copy(update={"supports": rows})
                          for k, prop in edge.properties.items()
                          if (rows := list(filter(visible, prop.supports)))}
            edges[key] = edge.model_copy(update={"supports": supports, "properties": properties})
    # Distinct edges can look identical after unauthorized properties are hidden.
    return TopologyPool.model_construct(case_id=topology.case_id, nodes=nodes, edges=edges)


def matches(value, address):
    if isinstance(value, dict):
        return any(matches(v, address) for v in value.values())
    if isinstance(value, list):
        return any(matches(v, address) for v in value)
    if isinstance(value, str):
        try:
            return (ip_interface(value).ip if "/" in value else ip_address(value)) == address
        except ValueError:
            pass
    return False


def inspect_topology(graph, query: Query):
    address = ip_address(query.address) if query.address else None
    selected = set()
    edges = []
    for edge in sorted(graph.edges.values(), key=lambda e: int(e.id[1:])):
        if edge.retracted:
            continue
        if query.relation and query.relation != edge.relation:
            continue
        if query.node and query.node not in (edge.source, edge.target):
            continue
        if address and not any(matches(prop.value, address) for prop in edge.properties.values()):
            continue
        edges.append(edge)
        selected.update((edge.source, edge.target))
    if not query.relation:
        selected.update(k for k, n in graph.nodes.items()
                        if not n.retracted and (not query.node or k == query.node) and (not address or any(
                            matches(v.value, address) for values in n.properties.values() for v in values
                        )))
    limit = query.limit
    names = sorted(selected)[:limit]
    rows = [content(graph.nodes[k]) for k in names]
    extra = {k for e in edges[:limit] for k in (e.source, e.target)} - set(names)
    rows.extend({"id": k, "type": graph.nodes[k].type} for k in sorted(extra))
    return {"nodes": sorted(rows, key=lambda r: r["id"]), "edges": [content(e) for e in edges[:limit]],
            "truncated": len(selected) > limit or len(edges) > limit}


def recalled_structure(graph, ref):
    key, _, version = ref.partition("@")
    basis = graph.citation_basis().get(key)
    if not basis or version and version != topology_version(basis):
        return None
    name = unquote(key.split(":", 2)[2])
    if key == entity_ref("node", name):
        return {"nodes": [content(graph.nodes[name])]}
    edge = graph.edges[name]
    return {"edges": [content(edge)], "nodes": [content(graph.nodes[n]) for n in sorted({edge.source, edge.target})]}


def authorized_feature_source(case, source, device):
    return (authorized_stdout(case, source) and is_configuration_source(source)
            and source.device.upper() == device.upper())


def source_lookup(tx, case, epochs, allow_text, reserve=None):
    lookup = bounded_lookup(tx, case, epochs, allow_text, reserve)

    def allowed(ref, basis):
        return basis == "unresolved" if ref == "task:question" else bool(lookup(ref))

    def visible(graph):
        selection = select_topology(graph, allowed)
        # Observation IDs can describe detector hints only. They cannot establish a
        # node, edge, ordinary property, Evidence grant or raw delivery receipt.
        if allow_text:
            for key, node in selection.nodes.items():
                for value in graph.nodes[key].properties.get("observed_features", ()):
                    if len(value.sources) != 1 or not value.sources[0].startswith("O"):
                        continue
                    source = tx.observation(case.case_id, value.sources[0])
                    if authorized_feature_source(case, source, key):
                        node.properties.setdefault("observed_features", []).append(value)
        return selection

    return lookup, visible
