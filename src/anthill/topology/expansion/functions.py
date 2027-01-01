"""Offline structural facts from one caller-selected snapshot, without Pool writes.

Nodes are (device, kind, local name). Edges carry a relation and refs consisting
of (observation ID, 1-based line). References to named objects do not imply
their definitions exist. Unrecognized syntax supplies no negative evidence.
"""

import re
from collections import defaultdict
from collections.abc import Iterable

import networkx as nx

from .inputs import CONFIGS, CliOutput, configured_ipv4, interfaces, port, snapshot
from .protocols import add_protocol_states, interface_scopes


def _config(graph, output, addresses):
    device = output.device
    root = (device, "device", device)
    graph.add_node(root)
    for name, vrf, refs, body in interfaces(output):
        interface = (device, "interface", name)
        graph.add_edge(root, interface, relation="has_interface", refs=refs)
        for line, ref in body:
            if addr := configured_ipv4(line):
                addresses[interface].append((vrf, str(addr), (*refs, ref)))
            elif line in {"ip nat inside", "ip nat outside"}:
                graph.add_edge(
                    interface,
                    (device, "nat_role", line.split()[-1]),
                    relation="nat_role",
                    refs=(*refs, ref),
                )
            elif match := re.fullmatch(r"vrrp vrid (\d+) virtual-ip (\S+)", line):
                graph.add_edge(
                    interface,
                    (device, "virtual_ip", match[2]),
                    relation="vrrp",
                    vrid=int(match[1]),
                    vrf=vrf,
                    refs=(*refs, ref),
                )
    _policies(graph, output, root)
    for line, ref in output.lines():
        if line.startswith(("hrp ", "ip nat ", "ip access-list ")):
            _bindings(graph, device, line, ref)


def _policies(graph, output, root):
    device = output.device
    zone = policy = rule = start = None
    for line, ref in output.lines():
        fields = line.split()
        if not fields or fields[0] in {"#", "!"}:
            zone = policy = rule = None
        elif fields[:2] == ["firewall", "zone"] and len(fields) >= 3:
            zone = (device, "zone", fields[-1])
            start = ref
            graph.add_edge(root, zone, relation="has_zone", refs=(ref,))
        elif line == "security-policy":
            policy = ref
            rule = None
        elif policy and line.startswith("rule name "):
            rule = (device, "rule", line[10:])
            start = ref
            graph.add_edge(root, rule, relation="has_rule", refs=(policy, ref))
        elif (
            policy
            and rule
            and fields[0]
            in {
                "source-zone",
                "destination-zone",
                "source-address",
                "destination-address",
                "service",
                "action",
            }
        ):
            kind = fields[0].split("-")[-1]
            graph.add_edge(
                rule,
                (device, kind, " ".join(fields[1:])),
                relation=fields[0],
                refs=(policy, start, ref),
            )
        elif zone and fields[:2] == ["add", "interface"] and len(fields) == 3:
            graph.add_edge(
                (device, "interface", port(fields[2])), zone, relation="in_zone", refs=(start, ref)
            )


def _bindings(graph, device, line, ref):
    fields = line.split()
    root = (device, "device", device)
    if line.startswith("hrp "):
        match fields:
            case ["hrp", "interface", name, "remote", peer]:
                graph.add_edge(
                    (device, "interface", port(name)),
                    (device, "ipv4", peer),
                    relation="hrp_remote",
                    refs=(ref,),
                )
            case ["hrp", "track", "interface", name]:
                graph.add_edge(
                    root, (device, "interface", port(name)), relation="hrp_track", refs=(ref,)
                )
            case ["hrp", ("enable" | "standby-device") as setting]:
                graph.add_edge(root, (device, "hrp", setting), relation="hrp_setting", refs=(ref,))
    elif match := re.fullmatch(r"ip nat inside source list (\S+) pool (\S+)( overload)?", line):
        graph.add_edge(
            (device, "acl", match[1]),
            (device, "nat_pool", match[2]),
            relation="nat_source",
            overload=bool(match[3]),
            refs=(ref,),
        )
    elif line.startswith("ip nat pool ") and len(fields) >= 6:
        graph.add_edge(
            root,
            (device, "nat_pool", fields[3]),
            relation="defines_pool",
            first=fields[4],
            last=fields[5],
            refs=(ref,),
        )
    elif match := re.fullmatch(r"ip access-list (?:standard|extended) (\S+)", line):
        graph.add_edge(root, (device, "acl", match[1]), relation="defines_acl", refs=(ref,))


def _hrp_pairs(graph, addresses):
    """Pair reciprocal heartbeat declarations, never infer HA health or traffic ownership."""
    bindings = defaultdict(dict)
    for interface, peer, edge in graph.edges(data=True):
        if edge["relation"] == "hrp_remote":
            for vrf, local, refs in addresses[interface]:
                bindings[vrf, local, peer[2]][interface] = (*refs, *edge["refs"])
    for (vrf, local, remote), endpoints in bindings.items():
        opposite = bindings.get((vrf, remote, local), {})
        if len(endpoints) != 1 or len(opposite) != 1:
            continue
        ((left, first),) = endpoints.items()
        ((right, second),) = opposite.items()
        if left[0] != right[0]:
            graph.add_edge(left, right, relation="hrp_peer_candidate", vrf=vrf, refs=first + second)


def functional_graph(outputs: Iterable[CliOutput], *, resolve_scope=None) -> nx.MultiDiGraph:
    """Explicit bindings and observed protocol states, without inferring traffic ownership."""
    graph = nx.MultiDiGraph()
    addresses = defaultdict(list)
    outputs = tuple(snapshot(outputs))
    if resolve_scope is None:
        resolve_scope = interface_scopes(outputs)
    for output in outputs:
        if output.command in CONFIGS:
            _config(graph, output, addresses)
        elif output.command in {
            "display vrrp verbose",
            "display ospf peer",
            "show ip ospf neighbor",
            "show ip ospf neighbors",
        }:
            add_protocol_states(graph, output, resolve_scope)
    _hrp_pairs(graph, addresses)
    return graph
