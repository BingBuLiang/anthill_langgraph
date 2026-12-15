"""Present an already source-filtered topology. Details remain available via query_topology."""

from anthill.host.policy import authorize_observation
from anthill.topology.query import source_lookup
from anthill.topology.versions import topology_version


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


def topology_snapshot(tx, case_id, epochs, allow_model_raw_output):
    case = tx.get(case_id)
    observations = tuple(
        row for row in tx.observations(case_id) if authorize_observation(case.task, row)
    )
    topology = tx.topology(case_id)
    _, visible_graph = source_lookup(tx, case, epochs, allow_model_raw_output)
    selection = visible_graph(topology)
    return case, selection, observations
