"""Choose model context from current source-filtered rows, without issuing receipts."""

from anthill.context.topology import focused_devices, interface_owner
from anthill.context.topology_projection import DISTANCE_RELATIONS
from anthill.host.history import GENERAL, SCOPING, VERIFIER


def select_topology(pool, pins, role, *, focus, readable, question, devices=(), targets=(),
                    handoff_domain=False):
    """Pins are exact versions. Only the passed authorized snapshot supplies details."""
    nodes = {row["id"]: row for pin, row in pins.items() if pin.startswith("topology:node:")}
    edges = {pin: row for pin, row in pins.items() if pin.startswith("topology:edge:")}
    explicit = {pins[p]["id"] for p in focus & pins.keys() if p.startswith("topology:node:")}
    for pin in focus & edges.keys():
        explicit.update((edges[pin]["source"], edges[pin]["target"]))
    owners = focused_devices(pool, explicit, (), readable)
    roots = owners | {k for k in explicit if nodes[k]["type"].lower() == "device"}
    selected = explicit | owners
    options = {"question": question, "focus": roots or explicit}
    scope = "case_authorized"
    if role == SCOPING:
        selected = set(nodes)
    elif role == GENERAL:
        scope = "handoff_domain" if handoff_domain else "message_focus"
        selected.update(focused_devices(pool, (), devices, readable))
        domain = {k.upper() for k in selected if nodes[k]["type"].lower() == "device"} & readable
        selected.update(k for k, node in pool.nodes.items() if interface_owner(node) in domain)
    elif role == VERIFIER:
        scope = "assignment_authorized"
        hypothesis = focused_devices(pool, (), targets, readable)
        selected.update(hypothesis)
        options = {"focus": hypothesis or roots or explicit,
                   "basis": "hypothesis_target" if hypothesis else "focus"}
        # Freeze the frontier before scanning edges, including any explicit interfaces.
        frontier = selected.copy()
        # An existing link can terminate at interface nodes rather than devices.
        # Use only unambiguous visible owners, without inventing device-level links.
        devices_in_focus = {k.upper() for k in roots | hypothesis} & readable
        frontier.update(k for k, node in pool.nodes.items()
                        if interface_owner(node) in devices_in_focus)
        for edge in edges.values():
            if edge["relation"] in DISTANCE_RELATIONS:
                endpoints = {edge["source"], edge["target"]}
                if endpoints & frontier:
                    selected.update(endpoints)
        selected.update(focused_devices(pool, selected - explicit, (), readable))
    else:
        raise ValueError("unknown topology scope")

    graph = {"scope": scope, "nodes": [nodes[k] for k in sorted(selected)],
             "edges": [e for e in edges.values()
                       if e["source"] in selected and e["target"] in selected]}
    return graph, options
