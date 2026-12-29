"""Present an already source-filtered topology. Details remain available via query_topology."""

from anthill.host.policy import authorize_observation
from anthill.topology.query import source_lookup
from anthill.topology.versions import topology_version


def interface_owner(node):
    if node.type.lower() == "interface":
        owners = {v.value.strip().upper() for v in node.properties.get("device", ())
                  if isinstance(v.value, str)}
        if len(owners) == 1:
            return owners.pop()
    return None


def focused_devices(pool, node_ids, fault_targets, readable):
    """Resolve explicit device IDs and one level of ownership in the visible graph."""
    devices = set(fault_targets)
    devices.update(owner for key in node_ids if (owner := interface_owner(pool.nodes[key])))
    devices.intersection_update(readable)
    if not devices:
        return set()
    matches = {}
    for key, node in pool.nodes.items():
        device = key.upper()
        if device in devices and node.type.lower() != "interface":
            matches.setdefault(device, set()).add(key)
    return {key for keys in matches.values() if len(keys) == 1 for key in keys}


def topology_overview(pool, can_view, verification):
    # An overview does not deliver the detailed entity or authorize a citation.
    basis = pool.citation_basis()
    nodes, edges, pins = {}, [], set()
    # Process nodes before edges so neither endpoint can bypass its own grant.
    for ref, row in sorted(basis.items(), key=lambda item: item[0].startswith("topology:edge:")):
        pin = f"{ref}@{topology_version(row)}"
        if not can_view(pin):
            continue
        if ref.startswith("topology:node:"):
            nodes[row["id"]] = {"id": row["id"], "type": row["type"]}
        elif row["source"] in nodes and row["target"] in nodes:
            edges.append({key: row[key] for key in ("id", "source", "relation", "target")})
        else:
            continue
        pins.add(pin)
    return {
        "scope": "assignment_authorized" if verification else "case_authorized",
        "nodes": [nodes[k] for k in sorted(nodes)],
        "edges": sorted(edges, key=lambda edge: edge["id"]),
    }, pins


def topology_snapshot(tx, case_id, allow_model_raw_output):
    case = tx.get(case_id)
    observations = tuple(
        row for row in tx.observations(case_id) if authorize_observation(case.task, row)
    )
    topology = tx.topology(case_id)
    _, visible_graph = source_lookup(tx, case, allow_model_raw_output)
    selection = visible_graph(topology)
    return case, selection, observations
