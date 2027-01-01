"""Candidate next hops for one IPv4 destination in a caller-selected routing domain."""

import re
from collections import defaultdict
from collections.abc import Iterable
from ipaddress import IPv4Address, IPv4Interface

import networkx as nx

from .inputs import CONFIGS, CliOutput, configured_ipv4, interfaces, parse_gap, port, snapshot
from .protocols import interface_scopes, scoped_vrrp_groups
from .routes import Route, RouteCountMismatch, longest_match, parse_routes


def _addresses(output, vrf, resolve_scope):
    if output.command in CONFIGS:
        for interface, scope, refs, body in interfaces(output):
            if scope != vrf:
                continue
            for line, ref in body:
                if address := configured_ipv4(line):
                    yield address, interface, (*refs, ref)
    elif output.command == "display vrrp verbose":
        for name, _, vip, state, refs, _, scope in scoped_vrrp_groups(output, resolve_scope):
            if scope == vrf and state.lower() == "master":
                yield IPv4Address(vip), name, refs
    elif output.vrf != vrf:
        return
    elif output.command == "ip addr":
        name = start = None
        for line, ref in output.lines():
            if match := re.match(r"\d+: ([^:]+):", line):
                name, start = match[1], ref
            elif name and line.startswith("inet "):
                address = IPv4Interface(line.split()[1]).ip
                if not address.is_loopback:
                    yield address, name, (start, ref)
    elif output.command in {
        "display ip interface brief",
        "show ip interface brief",
    }:
        for line, ref in output.lines():
            fields = line.split()
            if len(fields) >= 4 and re.fullmatch(r"[\d./]+", fields[1]):
                # A mixed VRP brief marks VPN interfaces without naming the VRF.
                # Only the scoped configuration can identify those owners.
                if output.command == "display ip interface brief" and len(fields) > 4:
                    if fields[4] != "--":
                        continue
                if fields[-2:] == ["up", "up"] or fields[2:4] == ["up", "up"]:
                    yield IPv4Interface(fields[1]).ip, port(fields[0]), (ref,)


def address_rows(outputs, vrf="default", *, resolve_scope=None):
    """Address ownership candidates, including observed VRRP masters."""
    outputs = tuple(snapshot(outputs))
    if resolve_scope is None:
        resolve_scope = interface_scopes(outputs)
    for output in outputs:
        for ip, interface, refs in _addresses(output, vrf, resolve_scope):
            yield dict(device=output.device, interface=interface, address=str(ip), refs=refs)


def _resolve(routes, target):
    """Resolve recursive gateways locally, keeping each branch and stopping cycles."""
    stack: list[tuple[Route, IPv4Address, tuple[Route, ...]]] = [
        (r, target, ()) for r in longest_match(routes, target)
    ]
    if not stack:
        yield (), target, "no_match"
    while stack:
        route, address, path = stack.pop()
        if route in path:
            yield path, address, "recursive_loop"
            continue
        chain = (*path, route)
        if route.interface.lower().startswith(("null", "blackhole")):
            yield chain, address, "discard"
        elif route.via and (route.via.version == 6 or route.interface.upper() == "VXLAN"):
            yield chain, route.via, "unresolved_overlay"
        elif route.interface:
            yield chain, route.via or address, "next_hop" if route.via or path else "connected"
        elif route.via:
            matches = longest_match(routes, route.via)
            if not matches:
                yield chain, route.via, "unresolved_gateway"
            stack.extend((r, route.via, chain) for r in matches)


def route_graph(
    outputs: Iterable[CliOutput], destination: str, vrf: str = "default"
) -> nx.MultiDiGraph:
    """Device graph with ECMP edges, local terminal rows and explicit unresolved branches.

    Supply one installed table per device/VRF in a single addressing domain.
    Unique IP ownership is only a candidate, not proof of forwarding or physical adjacency.
    """
    owners, tables, _ = route_inputs(snapshot(outputs), vrf)
    return build_route_graph(destination, vrf, owners, tables)


def route_inputs(outputs, vrf, gaps=None):
    """Keep address and route parsing independent, one complete capture at a time."""
    owners = defaultdict(lambda: defaultdict(set))
    tables = {}
    invalid = set()
    outputs = tuple(outputs)
    resolve_scope = interface_scopes(outputs)
    for output in outputs:
        try:
            addresses = list(_addresses(output, vrf, resolve_scope))
        except ValueError:
            if gaps is None:
                raise
            gaps.append(parse_gap(output, "address", "address_parse_failed"))
        else:
            for ip, interface, refs in addresses:
                owners[ip][output.device, interface].update(refs)
        try:
            rows = parse_routes(output, vrf)
        except ValueError as error:
            if gaps is None:
                raise
            if isinstance(error, RouteCountMismatch):
                gaps.append(
                    dict(
                        parse_gap(output, "route", "entry_count_mismatch"),
                        expected=error.expected,
                        parsed=error.parsed,
                    )
                )
            else:
                gaps.append(parse_gap(output, "route", "route_parse_failed"))
            invalid.add(output.device)
            continue
        if rows:
            if output.device in tables:
                if gaps is None:
                    raise ValueError(f"Multiple route tables for {output.device}/{vrf}")
                gaps.append(parse_gap(output, "route", "multiple_tables"))
                invalid.add(output.device)
            tables[output.device] = rows
    for device in invalid:
        tables.pop(device, None)
    return owners, tables, invalid


def build_route_graph(destination, vrf, owners, tables, *, incomplete=False):
    """Resolve validated tables without requiring ARP or MAC observations."""
    target = IPv4Address(destination)
    graph = nx.MultiDiGraph(destination=destination, vrf=vrf)
    for device, routes in tables.items():
        graph.add_node(device, terminals=[], route_observation=routes[0].refs[0][0])
        terminals = graph.nodes[device]["terminals"]

        for path, address, status in _resolve(routes, target):
            if not path:
                terminals.append({"status": "no_match"})
                continue
            refs = tuple(ref for row in path for ref in row.refs)
            data = dict(
                prefix=str(path[0].prefix),
                protocol=path[0].protocol,
                via=str(address),
                interface=path[-1].interface,
                refs=refs,
            )
            candidates = owners.get(address, {})
            if incomplete and status in {"connected", "next_hop"}:
                # A known peer remains a candidate, never a proven unique owner.
                data["ownership"] = "address_resolution_incomplete"
            if status in {"connected", "next_hop"} and len(candidates) == 1:
                (peer, incoming), sources = next(iter(candidates.items()))
                if peer != device:
                    data["refs"] = refs + tuple(sorted(sources))
                    graph.add_edge(
                        device, peer, relation="candidate_next_hop", peer_interface=incoming, **data
                    )
                    continue
                status = "local" if status == "connected" else "self_next_hop"
            elif incomplete and status in {"connected", "next_hop"} and not candidates:
                status = "address_resolution_incomplete"
            elif status in {"connected", "next_hop"} and candidates:
                status = "ambiguous_owner"
            elif status == "next_hop":
                status = "unknown_owner"
            terminals.append(dict(status=status, candidates=sorted(candidates), **data))
    return graph
