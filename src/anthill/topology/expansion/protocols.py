"""Observed VRRP and OSPF states, kept separate from configuration."""

import re

from .inputs import CONFIGS, interfaces, port


def interface_scopes(outputs):
    """Resolve mixed protocol captures by local interface in this snapshot only."""
    bindings = {}
    for output in outputs:
        if output.command not in CONFIGS:
            continue
        for name, vrf, refs, _ in interfaces(output):
            key = output.device, name
            if key in bindings:
                prior, sources = bindings[key]
                if prior != vrf:
                    vrf = None
                refs = (*sources, *refs)
            bindings[key] = vrf, refs

    def scope(output, interface):
        binding = bindings.get((output.device, interface))
        if binding is None:
            return output.vrf, ()
        vrf, refs = binding
        if output.vrf != "default" and output.vrf != vrf:
            return None, refs
        return vrf, refs if vrf != output.vrf else ()

    return scope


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


def scoped_vrrp_groups(output, scope):
    for name, vrid, vip, role, refs, mac in vrrp_groups(output):
        vrf, binding = scope(output, name)
        yield name, vrid, vip, role, (*refs, *binding), mac, vrf


def add_protocol_states(graph, output, scope):
    device = output.device
    if output.command == "display vrrp verbose":
        for name, vrid, vip, role, refs, _, vrf in scoped_vrrp_groups(output, scope):
            graph.add_edge(
                (device, "interface", name),
                (device, "virtual_ip", vip),
                relation="vrrp_state",
                state=role,
                vrid=vrid,
                vrf=vrf if vrf is not None else "unknown",
                refs=refs,
            )
        return
    interface = start = peer = router_id = peer_ref = None
    for line, ref in output.lines():
        if output.command in {"show ip ospf neighbor", "show ip ospf neighbors"}:
            fields = line.split()
            if len(fields) >= 6 and fields[1].isdigit() and "/" in fields[2]:
                interface = port(fields[-1])
                vrf, binding = scope(output, interface)
                graph.add_edge(
                    (device, "interface", interface),
                    (device, "ipv4", fields[-2]),
                    relation="ospf_neighbor",
                    state=fields[2].split("/")[0].upper(),
                    router_id=fields[0],
                    vrf=vrf if vrf is not None else "unknown",
                    refs=(ref, *binding),
                )
        elif output.command == "display ospf peer":
            if match := re.search(r"interface [\d.]+\s*\(([^)]+)\)", line):
                interface, start, peer = port(match[1]), ref, None
            elif match := re.match(r"Router ID:\s*(\S+)\s+Address\s*:\s*(\S+)", line):
                router_id, peer, peer_ref = match[1], match[2], ref
            elif interface and peer and (match := re.match(r"State\s*:\s*(\S+)", line)):
                vrf, binding = scope(output, interface)
                graph.add_edge(
                    (device, "interface", interface),
                    (device, "ipv4", peer),
                    relation="ospf_neighbor",
                    state=match[1].upper(),
                    router_id=router_id,
                    vrf=vrf if vrf is not None else "unknown",
                    refs=(start, peer_ref, ref, *binding),
                )
                peer = None
