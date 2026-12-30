"""Observed VRRP and OSPF states, kept separate from configuration."""

import re

from .inputs import port


def vrrp_groups(output):
    group = state = virtual_mac = None
    addresses = []
    for line, ref in output.lines():
        if match := re.fullmatch(r"(\S+) \| Virtual Router (\d+)", line):
            yield from ((*a, virtual_mac) for a in addresses)
            group = port(match[1]), int(match[2]), ref
            state = virtual_mac = None
            addresses = []
        elif match := re.fullmatch(r"State\s*:\s*(\S+)", line):
            state = match[1], ref
        elif group and state and (match := re.fullmatch(r"Virtual IP\s*:\s*([\d.]+)", line)):
            addresses.append((group[0], group[1], match[1], state[0], (group[2], state[1], ref)))
        elif group and (match := re.fullmatch(r"Virtual MAC\s*:\s*(\S+)", line)):
            virtual_mac = match[1], ref
    yield from ((*a, virtual_mac) for a in addresses)


def vrrp_states(output):
    for name, vrid, vip, role, refs, _ in vrrp_groups(output):
        yield name, vrid, vip, role, refs


def add_protocol_states(graph, output):
    device = output.device
    if output.command == "display vrrp verbose":
        for name, vrid, vip, role, refs in vrrp_states(output):
            graph.add_edge(
                (device, "interface", name),
                (device, "virtual_ip", vip),
                relation="vrrp_state",
                state=role,
                vrid=vrid,
                vrf=output.vrf,
                refs=refs,
            )
        return
    interface = start = peer = router_id = peer_ref = None
    for line, ref in output.lines():
        if output.command in {"show ip ospf neighbor", "show ip ospf neighbors"}:
            fields = line.split()
            if len(fields) >= 6 and fields[1].isdigit() and "/" in fields[2]:
                graph.add_edge(
                    (device, "interface", port(fields[-1])),
                    (device, "ipv4", fields[-2]),
                    relation="ospf_neighbor",
                    state=fields[2].split("/")[0].upper(),
                    router_id=fields[0],
                    vrf=output.vrf,
                    refs=(ref,),
                )
        elif output.command == "display ospf peer":
            if match := re.search(r"interface [\d.]+\s*\(([^)]+)\)", line):
                interface, start, peer = port(match[1]), ref, None
            elif match := re.match(r"Router ID:\s*(\S+)\s+Address\s*:\s*(\S+)", line):
                router_id, peer, peer_ref = match[1], match[2], ref
            elif interface and peer and (match := re.match(r"State\s*:\s*(\S+)", line)):
                graph.add_edge(
                    (device, "interface", interface),
                    (device, "ipv4", peer),
                    relation="ospf_neighbor",
                    state=match[1].upper(),
                    router_id=router_id,
                    vrf=output.vrf,
                    refs=(start, peer_ref, ref),
                )
                peer = None
