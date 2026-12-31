"""Single-VLAN projection over supplied physical links or named LLDP neighbors."""

import re
from collections.abc import Iterable
from dataclasses import dataclass

import networkx as nx

from .inputs import CONFIGS, CliOutput, Ref, port, snapshot
from .templates import records

type Endpoint = tuple[str, str]


@dataclass(frozen=True)
class Link:
    left: Endpoint
    right: Endpoint
    ref: Ref


def lldp_links(outputs: Iterable[CliOutput]) -> tuple[Link, ...]:
    """Named neighbors only. A chassis MAC alone does not identify a device."""
    links = []
    for output in snapshot(outputs):
        if output.command == "show lldp neighbors":
            for row, ref in records(output, "cisco_ios_show_lldp_neighbors"):
                peer = row["NEIGHBOR_NAME"]
                if peer != output.device:
                    links.append(
                        Link(
                            (output.device, port(row["LOCAL_INTERFACE"])),
                            (peer, port(row["NEIGHBOR_INTERFACE"])),
                            ref,
                        )
                    )
        elif output.command == "display lldp neighbor brief":
            for line, ref in output.lines():
                fields = line.split()
                if len(fields) != 4:
                    continue
                if fields[1].isdigit():
                    local, _, remote, peer = fields
                elif fields[3].isdigit():
                    local, peer, remote, _ = fields
                else:
                    continue
                if peer != output.device:
                    links.append(Link((output.device, port(local)), (peer, port(remote)), ref))
    return tuple(links)


_MEMBERSHIP = re.compile(
    r"(undo )?(port (?:trunk (?:allow-pass|permit)|default|access)"
    r"|switchport (?:access|trunk allowed)) vlan (.+)"
)
_PVID = re.compile(r"(?:port trunk pvid vlan|switchport trunk native vlan) (\d+)")


def _ranges(spec):
    for part in re.sub(r"\s+to\s+", "-", spec).replace(",", " ").split():
        first, _, last = part.partition("-")
        if first.isdecimal() and (last or first).isdecimal():
            yield int(first), int(last or first)


def _includes(spec, vlan):
    return any(first <= vlan <= last for first, last in _ranges(spec))


def vlan_hints(outputs):
    """Explicit mentions only. A range is not a list of active VLANs."""
    for output in snapshot(outputs):
        if output.command not in CONFIGS:
            continue
        for line, ref in output.lines():
            if match := _MEMBERSHIP.fullmatch(line):
                if match[1]:
                    continue
                spec = match[3]
            elif match := _PVID.fullmatch(line) or re.fullmatch(
                r"(?:vlan (?:batch )?|interface Vlan(?:if|-interface)?)([0-9, to-]+)", line
            ):
                spec = match[1]
            else:
                continue
            for first, last in _ranges(spec):
                if 1 <= first <= last <= 4094:
                    yield first, last, ref


def vlan_graph(
    outputs: Iterable[CliOutput], vlan: int, links: Iterable[Link] = ()
) -> nx.MultiGraph:
    """Device graph of explicit VLAN overlap. Parallel links retain their ports.

    stp is 'forwarding' only with both states observed for this VLAN's instance.
    Missing configuration is a gap, not proof of exclusion. No implicit VLANs,
    port-channel expansion or VLAN translation are assumed.
    """
    if not 1 <= vlan <= 4094:
        raise ValueError("Expected VLAN 1..4094")
    graph = nx.MultiGraph(vlan=vlan, unresolved=[])
    ports, pvid, mst, states, physical = _parse(outputs, vlan, links)
    pairs = {}
    for link in physical:
        pair = tuple(sorted((d, port(p)) for d, p in (link.left, link.right)))
        pairs.setdefault(pair, set()).add(link.ref)
    for pair, sources in sorted(pairs.items()):
        if not all(e in ports for e in pair):
            graph.graph["unresolved"].append((pair, "membership", tuple(sorted(sources))))
            continue
        tagged, statuses = set(), []
        for endpoint in pair:
            device, name = endpoint
            trunk, refs = ports[endpoint]
            sources.update(refs)
            native, native_ref = pvid.get(endpoint, (1, None))
            if native_ref:
                sources.add(native_ref)
            tagged.add(trunk and vlan != native)
            instance, mapping = mst.get(device, (0, None))
            if mapping:
                sources.add(mapping)
            state, state_ref = states.get((device, name, instance), ("unknown", None))
            statuses.append(state)
            if state_ref:
                sources.add(state_ref)
        refs = tuple(sorted(sources))
        if len(tagged) != 1:
            graph.graph["unresolved"].append((pair, "tag_mismatch", refs))
            continue
        if set(statuses) & {"discarding", "blocking", "disabled", "learning"}:
            stp = "blocked"
        elif statuses == ["forwarding", "forwarding"]:
            stp = "forwarding"
        else:
            stp = "unknown"
        graph.add_edge(
            pair[0][0],
            pair[1][0],
            ports=pair,
            refs=refs,
            tagged=tagged.pop(),
            relation="vlan_overlap",
            stp=stp,
        )
    return graph


def _parse(outputs, vlan, links):
    ports, pvid, mst, states = {}, {}, {}, {}
    outputs = tuple(snapshot(outputs))
    physical = [*links, *lldp_links(outputs)]
    for output in outputs:
        device = output.device
        endpoint = start = None
        for line, ref in output.lines():
            fields = line.split()
            if output.command == "display stp brief":
                if len(fields) >= 4 and fields[0].isdigit():
                    states[device, port(fields[1]), int(fields[0])] = fields[3].lower(), ref
            elif output.command in CONFIGS:
                if match := re.fullmatch(r"instance (\d+) vlan (.+)", line):
                    if _includes(match[2], vlan):
                        mst[device] = int(match[1]), ref
                elif line.startswith("interface "):
                    endpoint, start = (device, port(line[10:])), ref
                elif line in ("!", "#"):
                    endpoint = None
                elif endpoint:
                    if match := _PVID.fullmatch(line):
                        pvid[endpoint] = int(match[1]), ref
                    elif match := _MEMBERSHIP.fullmatch(line):
                        if _includes(match[3], vlan):
                            if match[1]:
                                ports.pop(endpoint, None)
                            else:
                                ports[endpoint] = "trunk" in match[2], (start, ref)

    return ports, pvid, mst, states, physical
