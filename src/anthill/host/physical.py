"""Initial physical facts from a frozen, authorized topology snapshot."""

from collections import defaultdict
from uuid import uuid4

from anthill.evidence.pool import register_span
from anthill.evidence.raw_outputs import RawOutputError
from anthill.evidence.sources import evidence_coordinates
from anthill.host.budget import BudgetResource, reserve_tool
from anthill.host.exceptions import BudgetExceeded
from anthill.topology.expansion import lldp_links
from anthill.topology.expansion.inputs import CONFIGS
from anthill.topology.expansion.layer3 import address_rows
from anthill.topology.pool import AddEdge, UpsertNode
from anthill.topology.query import source_lookup
from anthill.topology.versions import entity_ref, topology_version


def physical_facts(snapshot):
    """Keep unknown neighbors in the conflict check, never in the published inventory."""
    names = {o.device for o in snapshot.outputs}
    if len({name.upper() for name in names}) != len(names):
        return {}, [], []
    neighbors = defaultdict(set)
    local = {}
    candidates = []
    # A wrapped Cisco neighbor name may come from a different line than the ports.
    cisco = {
        o.observation_id: o.text.splitlines()
        for o in snapshot.outputs
        if o.command == "show lldp neighbors"
    }
    for link in lldp_links(snapshot.outputs):
        left = link.left
        right = (link.right[0].upper(), link.right[1])
        neighbors[left].add(right)
        neighbors[right].add(left)
        oid, line = link.ref
        if oid in cisco and link.right[0] not in cisco[oid][line - 1].split():
            continue
        if (
            right[0] in names
            and left[0] != right[0]
            and all(
                port and port.casefold() not in {"-", "n/a", "unknown", "none"}
                for port in (left[1], right[1])
            )
        ):
            local.setdefault(left, link.ref)
            candidates.append((left, right))
    pairs = []
    for left in sorted(local):
        if len(neighbors[left]) != 1:
            continue
        (right,) = neighbors[left]
        if right in local and left < right and neighbors[right] == {left}:
            pairs.append((left, right))
    # End hosts may have no LLDP. The interface header establishes local ownership only.
    for output in snapshot.outputs:
        if output.command == "ip addr":
            try:
                rows = list(address_rows([output]))
            except (ValueError, IndexError):
                continue
            for row in rows:
                local.setdefault((output.device, row["interface"]), row["refs"][0])
    # A matching configuration name can confirm a device without confirming a peer.
    identified = {device for device, _ in local}
    for output in snapshot.outputs:
        if output.device in identified or output.command not in CONFIGS:
            continue
        identities = [
            (line.split()[1].upper(), ref)
            for line, ref in output.lines()
            if line.startswith(("sysname ", "hostname ")) and len(line.split()) == 2
        ]
        if len(identities) == 1 and identities[0][0] == output.device:
            local[output.device, ""] = identities[0][1]
    confirmed = set(pairs)
    leads = [
        [":".join(a), ":".join(b)] for a, b in candidates if tuple(sorted((a, b))) not in confirmed
    ]
    return local, pairs, leads


def restore_physical(tx, case_id, snapshot):
    """Seed an empty graph once. No replay over Agent corrections or live observations."""
    original = tx.topology(case_id)
    if original.nodes:
        return
    try:
        local, pairs, leads = physical_facts(snapshot)
    except ValueError:
        return  # A parser gap cannot establish physical facts.
    if not local:
        return
    interfaces = [f"{device}:{port}" for device, port in local if port]
    if len(set(interfaces)) != len(interfaces) or set(interfaces) & {d for d, _ in local}:
        return
    # Parser line numbers use splitlines(), while the immutable archive indexes LF.
    outputs = {o.observation_id: o.text for o in snapshot.outputs}
    for oid in {ref[0] for ref in local.values()}:
        text = outputs[oid]
        if len(text.splitlines()) != text.count("\n") + int(not text.endswith("\n")):
            return
    graph = original.model_copy(deep=True)
    anchors = {}
    created = []
    cost = 0
    try:
        with tx.savepoint():
            for endpoint, (oid, line) in sorted(local.items()):
                device, port = endpoint
                interface = f"{device}:{port}"
                span, new = register_span(tx, case_id, oid, "stdout", line, line)
                _, _, _, start, end = evidence_coordinates(tx, case_id, span.span_id)
                if new:
                    created.append(span.span_id)
                    cost += end - start
                anchors[endpoint] = span.span_id
                support = dict(sources=[span.span_id], basis="observed")
                if device not in graph.nodes:
                    graph.apply(UpsertNode(id=device, type="device", **support))
                if not port:
                    continue
                graph.apply(
                    UpsertNode(
                        id=interface,
                        type="interface",
                        properties=dict(device=device, name=port),
                        **support,
                    )
                )
                graph.apply(
                    AddEdge(source=device, relation="has_interface", target=interface, **support)
                )
            for left, right in pairs:
                graph.apply(
                    AddEdge(
                        source=":".join(left),
                        relation="peer_of",
                        target=":".join(right),
                        sources=[anchors[left], anchors[right]],
                        basis="observed",
                        note="Reciprocal LLDP adjacency, not forwarding evidence",
                    )
                )
            quotas = {BudgetResource.EVIDENCE_ACCESS: 1}
            if cost:
                quotas[BudgetResource.MODEL_RAW_BYTES] = cost
            reserve_tool(tx, case_id, quotas, uuid4().hex, settle=True)
            tx.replace_topology(original, graph)
            tx.record(
                case_id,
                kind="physical_restored",
                snapshot=snapshot.version,
                evidence=created,
                adjacencies=len(pairs),
            )
        return leads
    except (BudgetExceeded, RawOutputError):
        return  # Keep ordinary Scoping available without a partial import.


def handoff_overview(tx, case_id):
    """Only IDs explicitly presented here become eligible for handoff."""
    _, visible = source_lookup(tx, tx.get(case_id), True)
    pool = visible(tx.topology(case_id))
    basis = pool.citation_basis()
    pins = {}

    def present(kind, name):
        key = entity_ref(kind, name)
        row = basis[key]
        pins[f"{key}@{topology_version(row)}"] = row
        return name

    devices = [present("node", n.id) for n in pool.nodes.values() if n.type == "device"]
    links = [
        [present("edge", e.id), e.source, e.target]
        for e in pool.edges.values()
        if e.relation == "peer_of"
    ]
    return dict(devices=devices, peer_of=links), pins
