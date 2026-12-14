"""Extract bounded local topology clues from already archived read-only CLI."""

import re
from collections import defaultdict
from collections.abc import Iterable, Iterator
from ipaddress import IPv4Address, IPv4Network, ip_address, ip_interface, ip_network
from typing import NamedTuple

from pydantic import JsonValue, ValidationError

from anthill.network.object_ref import ObjectRef
from anthill.evidence.status import ObservationStatus
from anthill.network.read_types import ObjectType
from anthill.network.reads import READ_CLI
from anthill.evidence.observation_records import ObservationRecord, RawOutputRef
from anthill.topology.relations import (
    NetworkRelationType,
    RelationInput,
    RelationOrigin,
    RouteNextHopRef,
    RouteObservation,
    TopologySource,
    UnresolvedRef,
)
from anthill.topology.pool import ObservedAttributes
from anthill.network.raw_outputs import RawOutputError, RawOutputStore
from anthill.network.vrp_topology import PLATFORM as VRP_REPLAY_PLATFORM

SOURCE_PREFIX = "cli-topology-v1:"
_SOURCE = re.compile(r"^cli-topology-v1:(obs:[^:]+):([a-f0-9]{64}):(\d{1,8}):(\d{1,8})$")
_INTERFACE = r"[a-zA-Z0-9][a-zA-Z0-9_.:/-]{0,79}"
_INTERFACE_HEADER = re.compile(rf"^\d+: ({_INTERFACE})(?:@[^: ]+)?:\s")
_MAC = re.compile(r"(?:[a-fA-F0-9]{2}:){5}[a-fA-F0-9]{2}")
_NEIGHBOR_COMMAND = re.compile(rf"ip (?:-[46] )?neigh(?: show(?: dev ({_INTERFACE}))?)?")
_LINUX_ROUTE = re.compile(r"ip (?:-([46]) )?route(?: show(?: table ([\w.-]+))?)?")
_TABLE = re.compile(r"(?:Routing Table|VPN-Instance)\s*:\s*([\w.-]+)", re.IGNORECASE)
_PUBLIC_RIB = re.compile(r"Routing Table\s*:\s*_public_", re.IGNORECASE)
SCOPED_ROUTE_RULE = "cli_route_record:v1"
_HUAWEI_TAIL = re.compile(rf"(\S+)\s+\d+\s+\d+\s+(?:([A-Z]+)\s+)?([\d.]+)\s+({_INTERFACE})")
_IOS_ROUTE = re.compile(r"^[A-Z][A-Z0-9*+%]*(?:\s+(?:IA|EX|[EN][12]))?\s+([\d.]+/\d+)\s+(.+)")
_WIDE_INTERFACE_HEADER = re.compile(
    r"Interface\s+Physical\s+Protocol\s+IP address/Mask\s+VPN instance\s+Description",
    re.IGNORECASE,
)
_WIDE_STATE = r"(?:\*?(?:up|down)(?:\([sl]\))?|--)"
_WIDE_INTERFACE_ROW = re.compile(
    rf"({_INTERFACE})\s+({_WIDE_STATE})\s+({_WIDE_STATE})\s+(\S+)\s+(\S+)(?:\s+.*)?",
)
_PHYSICAL_INTERFACE_HEADER = re.compile(
    r"Interface\s+PHY\s+Protocol\s+InUti\s+OutUti\s+inErrors\s+outErrors",
)
_PHYSICAL_INTERFACE_ROW = re.compile(
    rf"({_INTERFACE})(?:\(\d+(?:G|M)\))?\s+({_WIDE_STATE})\s+({_WIDE_STATE})"
    r"\s+(?:[\d.]+%|--)\s+(?:[\d.]+%|--)\s+\d+\s+\d+",
)
_COMPACT_IP_HEADER = re.compile(r"Interface\s+IP Address/Mask\s+Physical\s+Protocol(?:\s+VPN)?")
_COMPACT_IP_ROW = re.compile(
    rf"({_INTERFACE})(?:\(\d+(?:G|M)\))?\s+(\S+)\s+({_WIDE_STATE})\s+({_WIDE_STATE})(?:\s+([\w.-]+))?",
)
_OSPF_PROCESS = re.compile(r"OSPF Process (\d+) with Router ID ([\d.]+)")
_OSPF_INTERFACE = re.compile(rf"Area ([\d.]+) interface ([\d.]+)\s*\(({_INTERFACE})\)'s neighbors")
_OSPF_PEER = re.compile(r"Router ID:\s*([\d.]+)\s+Address\s*:\s*([\d.]+)")
_OSPF_FULL = re.compile(r"State\s*:\s*Full(?:\s+.*)?")
_MAX_INPUT_BYTES = 256 * 1024
_MAX_ROUTE_HINTS = 32
_MAX_NEIGHBORS = 24


class Line(NamedTuple):
    text: str
    start: int
    end: int


type Fields = dict[str, JsonValue]
type SourcedRow = tuple[Fields, tuple[Line, ...]]


def source_locator(ref: str) -> tuple[str, str, int, int] | None:
    """Decode the versioned Observation, stdout digest and exact byte interval."""
    match = _SOURCE.fullmatch(ref)
    if match is None:
        return None
    return match[1], match[2], int(match[3]), int(match[4])


def archived_cli_source(
    observation_id: str, digest: str, ranges: Iterable[tuple[int, int]],
) -> TopologySource:
    """Point to the exact archived stdout rows supporting a derived topology fact."""
    return TopologySource(origin=RelationOrigin.OBSERVATION_DERIVED, refs=tuple(
        f"{SOURCE_PREFIX}{observation_id}:{digest}:{start}:{end}"
        for start, end in dict.fromkeys(ranges)
    ))


def _lines(
    data: bytes, *, complete: bool, offset: int = 0, first_aligned: bool = True,
) -> Iterator[Line]:
    boundary = offset + len(data)
    for row in data.splitlines(keepends=True):
        end = offset + len(row)
        if not complete and end == boundary and not row.endswith((b"\r", b"\n")):
            break
        if first_aligned:
            try:
                yield Line(row.decode().strip(), offset, end)
            except UnicodeDecodeError:
                yield Line("", offset, end)
        offset, first_aligned = end, True


def _field(words: list[str], key: str) -> str | None:
    if key in words:
        index = words.index(key)
        if index + 1 < len(words):
            return words[index + 1]
    return None


def _address(value: str | None) -> str | None:
    if not value or "%" in value:
        return None
    try:
        address = ip_address(value)
    except ValueError:
        return None
    if address.is_unspecified or address.is_loopback or address.is_multicast:
        return None
    return str(address)


def _prefix(value: str, ipv6: bool = False) -> str | None:
    if value == "default":
        return "::/0" if ipv6 else "0.0.0.0/0"
    try:
        network = ip_network(value, strict=True)
    except ValueError:
        return None
    return str(network)


def _linux_addresses(lines: Iterator[Line]) -> Iterator[tuple[str, str, JsonValue, tuple[Line, ...]]]:
    interface = ""
    header = None
    addresses: dict[str, list[SourcedRow]] = defaultdict(list)
    for line in lines:
        if match := _INTERFACE_HEADER.match(line.text):
            interface, header = match[1], line
            yield interface, "", None, (line,)
            continue
        if not line.text or re.match(r"^\d+:", line.text):
            header = None
        if header is None:
            continue
        words = line.text.split()
        if len(words) < 2:
            continue
        if words[0] == "link/ether" and _MAC.fullmatch(words[1]):
            yield interface, "mac_address", words[1].lower(), (header, line)
        elif words[0] in {"inet", "inet6"} and "/" in words[1]:
            try:
                address = ip_interface(words[1])
            except ValueError:
                continue
            if (address.version == 6) != (words[0] == "inet6"):
                continue
            row: Fields = {"address": str(address), "family": f"ipv{address.version}"}
            if scope := _field(words, "scope"):
                row["address_scope"] = scope
            addresses[interface].append((row, (header, line)))
    for name, entries in addresses.items():
        yield name, "ip_addresses", *(_aggregate(entries))


def _neighbors(lines: Iterator[Line], interface_filter: str | None) -> Iterator[tuple[str, SourcedRow]]:
    for line in lines:
        words = line.text.split()
        if not words or words[-1] not in {"REACHABLE", "STALE", "DELAY", "PROBE", "PERMANENT", "NOARP"}:
            continue
        ip = _address(words[0])
        interface = _field(words, "dev") or interface_filter
        mac = _field(words, "lladdr")
        if (
            ip and mac and _MAC.fullmatch(mac) and interface and re.fullmatch(_INTERFACE, interface)
            and interface_filter in {None, interface}
        ):
            yield interface, ({"ip": ip, "mac": mac.lower(), "state": words[-1]}, (line,))


def _route(prefix: str, table: str, interface: str | None, gateway: str | None) -> Fields | None:
    if interface and (not re.fullmatch(_INTERFACE, interface) or interface.lower().startswith(("null", "discard"))):
        return None
    if not (interface or gateway):
        return None
    row: Fields = {"prefix": prefix, "routing_context": table}
    if gateway:
        row["next_hop"] = gateway
    if interface:
        row["out_interface"] = interface
    return row


def _linux_routes(lines: Iterator[Line], family: str | None, command_table: str | None) -> Iterator[SourcedRow]:
    prefix = None
    header = None
    table = command_table or "main"
    for line in lines:
        words = line.text.split()
        if not words:
            prefix = header = None
            continue
        if words[0] != "nexthop":
            prefix = _prefix(words[0], family == "6")
            header = line
            table = _field(words, "table") or command_table or "main"
        if prefix is None or header is None:
            continue
        # iproute2 may print nexthop segments inline or as indented continuation lines.
        marker = " ".join(words if words[0] == "nexthop" else words[1:])
        segments = re.split(r"(?:^| )nexthop ", marker)
        for segment in segments:
            fields = segment.split()
            gateway = _address(_field(fields, "via"))
            if "via" in fields and gateway is None:
                continue
            interface = _field(fields, "dev")
            if hint := _route(prefix, table, interface, gateway):
                yield hint, (header,) if header == line else (header, line)


def _router_routes(lines: Iterator[Line], *, huawei: bool, command_table: str | None) -> Iterator[SourcedRow]:
    table = command_table or "default"
    table_header = None
    prefix = None
    header = None
    for line in lines:
        if match := _TABLE.fullmatch(line.text):
            table = "default" if match[1] == "_public_" else match[1]
            table_header = line
            prefix = header = None
            continue
        if huawei:
            first, _, tail = line.text.partition(" ")
            if candidate := _prefix(first):
                prefix, header, text = candidate, line, tail.strip()
            else:
                text = line.text
            if match := _HUAWEI_TAIL.fullmatch(text):
                protocol, flags, next_hop, interface = match.groups()
                if flags and ("B" in flags or "T" in flags):
                    continue
                gateway = None if protocol == "Direct" else _address(next_hop)
                if protocol != "Direct" and gateway is None:
                    continue
            else:
                prefix = header = None
                continue
        else:
            if match := _IOS_ROUTE.fullmatch(line.text):
                prefix, header, text = _prefix(match[1]), line, match[2]
            elif line.text.startswith(("[", "via ")):
                text = line.text
            else:
                prefix = header = None
                continue
            fields = text.replace(",", " ").split()
            gateway = _address(_field(fields, "via"))
            if "via" in fields and gateway is None:
                continue
            if "via" not in fields and not text.startswith("is directly connected,"):
                continue
            interface = fields[-1] if fields and re.fullmatch(_INTERFACE, fields[-1]) else None
            if interface and (_address(interface) or re.fullmatch(r"\d+:\d+:\d+", interface)):
                interface = None
        if prefix and header and (hint := _route(prefix, table, interface, gateway)):
            yield hint, tuple(dict.fromkeys(item for item in (table_header, header, line) if item is not None))


def _aggregate(rows: list[SourcedRow]) -> tuple[list[JsonValue], tuple[Line, ...]]:
    values: list[JsonValue] = []
    for value, _ in rows:
        if value not in values:
            values.append(value)
    return values, tuple(dict.fromkeys(line for _, lines in rows for line in lines))


def _selected_routes(rows: Iterator[SourcedRow]) -> Iterator[SourcedRow]:
    by_prefix: dict[tuple[str, str], list[SourcedRow]] = defaultdict(list)
    for row in rows:
        by_prefix[(str(row[0]["routing_context"]), str(row[0]["prefix"]))].append(row)
    ranked = sorted(by_prefix.values(), key=lambda group: (
        not str(group[0][0]["prefix"]).endswith("/0"), all("next_hop" in row[0] for row in group),
    ))
    remaining = _MAX_ROUTE_HINTS
    for group in ranked:
        if len(group) <= remaining:
            yield from group
            remaining -= len(group)
        if not remaining:
            break


def scoped_public_ipv4_route(
    observation: ObservationRecord, stdout: RawOutputRef, data: bytes,
    ranges: Iterable[tuple[int, int]], expected: RouteObservation,
) -> tuple[tuple[int, int], ...]:
    """Prove one complete recorded Huawei public IPv4 RIB row from cited ranges only."""
    request = observation.request
    value = expected.model_dump(mode="json", exclude_none=True)
    if (
        request is None or request.operation != READ_CLI
        or not observation.matches_request(request)
        or observation.status != ObservationStatus.SUCCEEDED
        or request.args.get("command") != "display ip routing-table"
        or observation.payload.get("executed_command") != "display ip routing-table"
        or observation.payload.get("platform") not in {"vrp", VRP_REPLAY_PLATFORM}
        or stdout.stream != "stdout" or len(data) != stdout.captured_bytes
        or not 0 < len(data) <= _MAX_INPUT_BYTES
        or expected.routing_context != "default" or ":" in expected.prefix
        or expected.next_hop is None or expected.out_interface is None
    ):
        return ()
    # Allowed ranges may overlap or meet at a split row. Never concatenate two
    # non-contiguous excerpts to manufacture one record or a missing table header.
    merged: list[tuple[int, int]] = []
    for start, end in sorted(ranges):
        if not 0 <= start < end <= len(data):
            return ()
        if merged and start <= merged[-1][1]:
            first, prior_end = merged[-1]
            merged[-1] = first, max(prior_end, end)
        else:
            merged.append((start, end))

    matched = []
    for start, end in merged:
        # Neighbouring bytes are used only to detect split line delimiters.
        aligned = start == 0 or data[start - 1:start] == b"\n" or (
            data[start - 1:start] == b"\r" and data[start:start + 1] != b"\n"
        )
        if data[end - 1:end + 1] == b"\r\n":
            end -= 1
        lines = tuple(_lines(
            data[start:end], offset=start, first_aligned=aligned,
            complete=end == len(data) and stdout.capture_complete
            and not stdout.truncated and not observation.truncated,
        ))
        public = [line for line in lines if _PUBLIC_RIB.fullmatch(line.text)]
        if len(public) > 1:
            return ()
        if not public:
            continue
        for fields, origins in _router_routes(iter(lines), huawei=True, command_table=None):
            if fields["prefix"] != expected.prefix or fields["routing_context"] != "default":
                continue
            if len(origins) < 2 or origins[0] != public[0]:
                continue
            matched.append((fields, origins))
    if len(matched) != 1:
        return ()
    fields, origins = matched[0]
    if fields != value or len(origins) != 2:  # A wrapped/multiple next-hop record is not this rule.
        return ()
    return tuple((line.start, line.end) for line in origins)


def _wide_interfaces(
    lines: Iterator[Line],
) -> Iterator[tuple[str, str, JsonValue, tuple[Line, ...]]]:
    """Interpret this table shape without inferring the device's platform."""
    in_table = False
    addresses: dict[str, list[SourcedRow]] = defaultdict(list)
    for line in lines:
        if _WIDE_INTERFACE_HEADER.fullmatch(line.text):
            in_table = True
            continue
        if line.text.startswith(("<", "Interface ")):
            in_table = False
        if not in_table or not (match := _WIDE_INTERFACE_ROW.fullmatch(line.text)):
            continue
        name, physical, protocol, address, vpn = match.groups()
        yield name, "", None, (line,)
        for field, value in (("physical_state", physical), ("protocol_state", protocol)):
            if value != "--":
                yield name, field, value.lstrip("*").partition("(")[0], (line,)
        if "/" not in address or "%" in address:
            continue
        try:
            interface = ip_interface(address)
        except ValueError:
            continue
        if interface.ip.is_unspecified:
            continue
        entry = {"address": str(interface), "family": f"ipv{interface.version}"}
        if vpn != "--":
            entry["routing_context"] = vpn
        addresses[name].append((entry, (line,)))
    for name, entries in addresses.items():
        yield name, "ip_addresses", *_aggregate(entries)


def _reciprocal_ospf_rows(lines: Iterable[Line]) -> Iterator[tuple[str, Fields, tuple[Line, ...]]]:
    process = area = peer = None
    for line in lines:
        if (row := _OSPF_PROCESS.fullmatch(line.text)):
            process, area, peer = (row.groups(), line), None, None
        elif line.text.startswith(("OSPF Process ", "VPN-Instance", "VPN instance", "VPN-Instance:")):
            # An unrecognized process/VRF block must not inherit the prior identity.
            process = area = peer = None
        elif (row := _OSPF_INTERFACE.fullmatch(line.text)):
            area, peer = (row.groups(), line), None
        elif (row := _OSPF_PEER.fullmatch(line.text)):
            peer = row.groups(), line
        elif _OSPF_FULL.fullmatch(line.text) and process and area and peer:
            (process_id, router_id), head = process
            (area_id, local_ip, interface), port = area
            (peer_router, peer_ip), neighbor = peer
            peer = None
            try:
                values = tuple(map(ip_address, (router_id, local_ip, area_id, peer_router, peer_ip)))
            except ValueError:
                continue
            if any(ip.version != 4 for ip in values):
                continue
            yield interface, {
                "process": process_id, "router_id": str(values[0]), "local_ip": str(values[1]),
                "area": str(values[2]), "peer_router": str(values[3]), "peer_ip": str(values[4]),
                "state": "Full",
            }, (head, port, neighbor, line)
        elif line.text.startswith("State"):
            peer = None


def _ios_interface_name(name: str) -> str:
    # The local IOS LLDP table abbreviates its own interfaces. Never expand a
    # remote Port ID using the local vendor's grammar.
    for short, full in (("Gi", "GigabitEthernet"), ("Po", "Port-channel"), ("Te", "TenGigabitEthernet")):
        if re.fullmatch(rf"{short}[0-9][0-9./]*", name):
            return full + name[len(short):]
    return name


def _ios_ospf_config(lines: Iterable[Line]) -> Iterator[tuple[str, SourcedRow]]:
    """Positive address, router ID and network/area declarations; not an adjacency.

    Delimited default-instance stanzas only. Unknown/overlapping process or area
    mappings, unnumbered addresses, VRF membership or explicit interface-level
    OSPF overrides are deliberately not resolved by this bounded rule.
    """
    stanzas = []
    current = []
    for line in lines:
        if line.text == "!":
            if current:
                stanzas.append(current)
            current = []
        elif line.text:
            current.append(line)
    processes, ports = [], []
    for head, *body in stanzas:
        if m := re.fullmatch(r"router ospf (\d+)", head.text):
            rid = [row for row in body if re.fullmatch(r"router-id [\d.]+", row.text)]
            if len(rid) != 1 or not _address(rid[0].text.split()[1]):
                continue
            for row in body:
                net = re.fullmatch(r"network ([\d.]+) ([\d.]+) area ([\d.]+)", row.text)
                if not net:
                    continue
                try:
                    mask = IPv4Address(int(IPv4Address(net[2])) ^ 0xffffffff)
                    prefix = IPv4Network((net[1], str(mask)), strict=False)
                    area = str(IPv4Address(int(net[3]) if net[3].isdecimal() else net[3]))
                except ValueError:
                    continue
                processes.append((prefix, m[1], rid[0].text.split()[1], area, (head, rid[0], row)))
        elif m := re.fullmatch(rf"interface ({_INTERFACE})", head.text):
            if any(row.text.startswith(("vrf ", "ip vrf ", "ip unnumbered ", "ip ospf area "))
                   or re.match(r"ip ospf \d+ area ", row.text) for row in body):
                continue
            primaries = [row for row in body if re.fullmatch(r"ip address [\d.]+ [\d.]+", row.text)]
            if len(primaries) == 1:
                row = primaries[0]
                try:
                    ip = ip_interface("/".join(row.text.split()[2:]))
                except ValueError:
                    continue
                ports.append((_ios_interface_name(m[1]), ip.ip, (head, row)))
    for name, ip, origins in ports:
        matches = [(process, rid, area, rows) for net, process, rid, area, rows in processes if ip in net]
        if len(matches) == 1:
            process, rid, area, rows = matches[0]
            yield name, ({"local_ip": str(ip), "router_id": rid, "process": process,
                          "area": area, "routing_context": "default"}, (*origins, *rows))


def _ios_full_neighbors(lines: Iterable[Line]) -> Iterator[tuple[str, Fields, tuple[Line, ...]]]:
    header = None
    for line in lines:
        if re.fullmatch(r"Neighbor ID\s+Pri\s+State\s+Dead Time\s+Address\s+Interface", line.text):
            header = line
        elif header:
            match = re.fullmatch(
                rf"([\d.]+)\s+\d+\s+FULL/\s*(?:-|DR|BDR|DROTHER)\s+"
                rf"\d+:\d+:\d+\s+([\d.]+)\s+({_INTERFACE})", line.text,
            )
            if match and _address(match[1]) and _address(match[2]):
                yield _ios_interface_name(match[3]), {
                    "peer_router": match[1], "peer_ip": match[2], "state": "Full",
                }, (header, line)


def _arp_rows(lines: Iterable[Line], *, ios: bool) -> Iterator[tuple[str, SourcedRow]]:
    header = None
    pattern = (r"Protocol\s+Address\s+Age \(min\)\s+Hardware Addr\s+Type\s+Interface" if ios else
               r"IP ADDRESS\s+MAC ADDRESS\s+EXP\(M\) TYPE/VLAN\s+INTERFACE\s+VPN-INSTANCE")
    for line in lines:
        if re.fullmatch(pattern, line.text):
            header = line
        elif header:
            if ios:
                m = re.fullmatch(rf"Internet\s+([\d.]+)\s+(\d+|-)\s+([0-9a-fA-F]{{4}}(?:\.[0-9a-fA-F]{{4}}){{2}})"
                                 rf"\s+ARPA\s+({_INTERFACE})", line.text)
                if not m or not _address(m[1]):
                    continue
                addr, age, mac, iface = m.groups()
                kind = "DYNAMIC" if age.isdecimal() else "NON_AGING"
                context = "default"  # unqualified global show ip arp
            else:
                m = re.fullmatch(rf"([\d.]+)\s+([0-9a-fA-F]{{4}}(?:-[0-9a-fA-F]{{4}}){{2}})\s+"
                                 rf"(?:(\d+)\s+)?(I|D/\d+)\s+({_INTERFACE})(?:\s+([\w.-]+))?", line.text)
                if not m or not _address(m[1]):
                    continue
                addr, mac, _, typ, iface, vpn = m.groups()
                kind, context = ("INTERFACE" if typ == "I" else "DYNAMIC"), vpn or "default"
            raw = mac.replace(".", "").replace("-", "").lower()
            yield iface, ({"ip": addr, "mac": ":".join(raw[n:n+2] for n in range(0,12,2)),
                           "type": kind, "routing_context": context}, (header, line))


def extract_cli_topology(
    observation: ObservationRecord, archive: RawOutputStore,
) -> tuple[ObservedAttributes, ...]:
    """Return attribute writes for the canonical pool, with no separate Evidence rows."""
    request = observation.request
    if (
        request is None or not observation.matches_request(request) or request.operation != READ_CLI
        or observation.payload.get("cli_status") in {"COMMAND_ERROR", "EMPTY_OUTPUT"}
        or observation.status is not ObservationStatus.SUCCEEDED
        or observation.raw_archive_status != "AVAILABLE"
    ):
        return ()
    command = request.args.get("command")
    platform = observation.payload.get("platform")
    if not isinstance(platform, str) or not isinstance(command, str) or observation.payload.get("executed_command") != command:
        return ()
    linux = platform in {"ctbench-ip", "linux"}
    addr = linux and command in {"ip addr", "ip addr show", "ip -4 addr", "ip -6 addr"}
    wide_interfaces = (
        observation.payload.get("source") == "CTBENCH_STATIC_REPLAY"
        and platform in {"ctbench-display", VRP_REPLAY_PLATFORM}
        and command == "display ip interface brief"
    )
    physical_interfaces = (
        observation.payload.get("source") == "CTBENCH_STATIC_REPLAY"
        and platform == "ctbench-display" and command == "display interface brief"
    )
    neigh = _NEIGHBOR_COMMAND.fullmatch(command) if linux else None
    linux_route = _LINUX_ROUTE.fullmatch(command) if linux else None
    vrp = re.fullmatch(r"display ip routing-table(?: vpn-instance ([\w.-]+))?", command) if (
        platform in {"ctbench-display", VRP_REPLAY_PLATFORM, "vrp"}
    ) else None
    ios = re.fullmatch(r"show ip route(?: vrf ([\w.-]+))?", command) if (
        platform in {"ctbench-show", "ios", "ios-xe"}
    ) else None
    lldp = (
        platform in {"ctbench-display", VRP_REPLAY_PLATFORM, "vrp"}
        and command == "display lldp neighbor brief"
    )
    ospf = (
        platform in {"ctbench-display", VRP_REPLAY_PLATFORM, "vrp"}
        and command == "display ospf peer"
    )
    cisco = platform in {"ctbench-show", "ios", "ios-xe"}
    huawei = platform in {"ctbench-display", VRP_REPLAY_PLATFORM, "vrp"}
    ios_neighbors = cisco and command == "show ip ospf neighbor"
    ios_config = cisco and command == "show running-config"
    ios_ip = cisco and command == "show ip interface brief"
    ios_lldp = cisco and command == "show lldp neighbors"
    arp = (cisco and command == "show ip arp") or (huawei and command == "display arp")
    if not (
        addr or wide_interfaces or physical_interfaces or neigh or linux_route or vrp or ios
        or lldp or ospf or ios_neighbors or ios_config or ios_ip or ios_lldp or arp
    ):
        return ()
    stdout = next((ref for ref in observation.raw_output_refs if ref.stream == "stdout"), None)
    if stdout is None or not 0 < stdout.captured_bytes <= _MAX_INPUT_BYTES:
        return ()
    try:
        data = archive.read_capture(stdout.digest, stdout.captured_bytes, account=lambda _: None)
    except RawOutputError:
        return ()
    lines = _lines(data, complete=stdout.capture_complete and not stdout.truncated and not observation.truncated)
    writes: list[ObservedAttributes] = []
    device = ObjectRef(object_type=ObjectType.DEVICE, identity={"device": observation.device})

    def append(name: str | None, field: str, value: JsonValue, origins: tuple[Line, ...]) -> None:
        source = archived_cli_source(
            observation.observation_id, stdout.digest, ((line.start, line.end) for line in origins),
        )
        if not writes:
            writes.append((device, {}, source))
        entity = device if name is None else ObjectRef(
            object_type=ObjectType.INTERFACE, identity={"device": observation.device, "name": name},
        )
        writes.append((entity, {field: value} if field else {}, source))

    if ios_config:
        if stdout.capture_complete and not stdout.truncated and not observation.truncated:
            for name, (fields, origins) in _ios_ospf_config(lines):
                append(name, "ospf_interface_config", fields, origins)
    elif ios_ip:
        header = None
        for line in lines:
            if re.fullmatch(r"Interface\s+IP-Address\s+OK\? Method Status\s+Protocol", line.text):
                header = line
            elif header:
                row = re.fullmatch(rf"({_INTERFACE})\s+([\d.]+)\s+(?:YES|NO)\s+\S+\s+"
                                   r"(?:up|down|administratively down)\s+(?:up|down)", line.text)
                if row and _address(row[2]):
                    # No prefix length or routing context in this view.
                    append(_ios_interface_name(row[1]), "ip_address", row[2], (header, line))
    elif arp:
        by_interface: dict[str, list[SourcedRow]] = defaultdict(list)
        arp_lines = tuple(lines)
        if cisco and any(re.search(r"\b(?:VRF|VPN[- ]instance)\b", row.text, re.I) for row in arp_lines):
            return ()  # no unscoped ARP binding from a named/mixed table
        for index, (name, entry) in enumerate(_arp_rows(arp_lines, ios=cisco)):
            if index >= _MAX_NEIGHBORS:
                break
            by_interface[name].append(entry)
        for name, rows in by_interface.items():
            append(name, "reported_neighbors", *_aggregate(rows))
    elif ospf or ios_neighbors:
        by_interface = defaultdict(list)
        for index, (name, fields, origins) in enumerate((_reciprocal_ospf_rows if ospf else _ios_full_neighbors)(lines)):
            if index >= _MAX_NEIGHBORS:
                break
            by_interface[name].append((fields, origins))
        for name, entries in by_interface.items():
            append(name, "ospf_peer_reports", *_aggregate(entries))
    elif lldp or ios_lldp:
        header_seen = False
        for line in lines:
            if ios_lldp and re.fullmatch(r"Device ID\s+Local Intf\s+Hold-time\s+Capability\s+Port ID", line.text):
                header_seen = True
                continue
            if not ios_lldp and re.fullmatch(
                r"Local Interface\s+Exptime\(s\)\s+Neighbor Interface\s+Neighbor Device",
                line.text, re.IGNORECASE,
            ):
                header_seen = True
                continue
            if not header_seen or len(writes) >= _MAX_NEIGHBORS:
                continue
            if ios_lldp:
                row = re.fullmatch(rf"([A-Za-z0-9][A-Za-z0-9_.:-]{{0,119}})\s+({_INTERFACE})\s+"
                                   rf"\d+\s+[RBTCWPSO,]+\s+({_INTERFACE})", line.text)
                if row is None:
                    continue
                neighbor, local, remote = row.groups()
                local = _ios_interface_name(local)
            else:
                match = re.fullmatch(
                    rf"({_INTERFACE})\s+\d+\s+({_INTERFACE})\s+([A-Za-z0-9][A-Za-z0-9_.:-]{{0,119}})",
                    line.text,
                )
                if match is None:
                    continue
                local, remote, neighbor = match.groups()
            source = archived_cli_source(
                observation.observation_id, stdout.digest, ((line.start, line.end),),
            )
            try:
                report = RelationInput(
                    case_id=observation.case_id, relation_type=NetworkRelationType.NEIGHBOR_REPORTED,
                    source_object=ObjectRef(object_type=ObjectType.INTERFACE, identity={
                        "device": observation.device, "name": local,
                    }),
                    target_object=UnresolvedRef(
                        kind="REPORTED_ENDPOINT", observer=observation.device.upper(),
                        local_interface=local,
                        reported_device=neighbor.upper(), reported_interface=remote,
                    ),
                    material=source,
                )
            except ValidationError:
                continue
            writes.append((report, {}, source))
    elif addr:
        for name, field, value, origins in _linux_addresses(lines):
            append(name, field, value, origins)
    elif physical_interfaces:
        header_seen = False
        for line in lines:
            if _PHYSICAL_INTERFACE_HEADER.fullmatch(line.text):
                header_seen = True
                continue
            if header_seen and (match := _PHYSICAL_INTERFACE_ROW.fullmatch(line.text)):
                name, physical, protocol = match.groups()
                append(name, "physical_state", physical, (line,))
                append(name, "protocol_state", protocol, (line,))
    elif wide_interfaces:
        rows = tuple(lines)
        for name, field, value, origins in _wide_interfaces(iter(rows)):
            append(name, field, value, origins)
        if any(_COMPACT_IP_HEADER.fullmatch(line.text) for line in rows):
            for line in rows:
                if (match := _COMPACT_IP_ROW.fullmatch(line.text)) and (value := _address(match[2].split("/")[0])):
                    try:
                        address = ip_interface(match[2])
                    except ValueError:
                        continue
                    if "/" in match[2]:
                        append(match[1], "ip_addresses", [{
                            "address": str(address), "family": f"ipv{address.version}",
                            **({"routing_context": match[5]} if match[5] not in {None, "--"} else {}),
                        }], (line,))
    elif neigh:
        by_interface: dict[str, list[SourcedRow]] = defaultdict(list)
        for index, (name, entry) in enumerate(_neighbors(lines, neigh[1])):
            if index >= _MAX_NEIGHBORS:
                break
            by_interface[name].append(entry)
        for name, entries in by_interface.items():
            append(name, "reported_neighbors", *_aggregate(entries))
    else:
        if linux_route:
            rows = _linux_routes(lines, linux_route[1], linux_route[2])
        else:
            assert vrp or ios
            rows = _router_routes(lines, huawei=vrp is not None, command_table=(vrp or ios)[1])
        # Derive only a local connected-prefix candidate, from the same
        # complete IOS RIB. Preserve the original gateway-only route identity.
        # Never use a route to a NAT alias / local host IP as a connected segment.
        connected = defaultdict(list)
        other_prefixes = defaultdict(set)
        if ios and stdout.capture_complete and not stdout.truncated and not observation.truncated:
            rows = tuple(rows)
            for info, basis in rows:
                network = ip_network(str(info["prefix"]))
                table = info["routing_context"]
                if ("next_hop" not in info and "out_interface" in info
                    and any(re.match(r"^C\s+", line.text) for line in basis)
                    and 0 < network.prefixlen < network.max_prefixlen):
                    connected[table].append((network, info, basis))
                else:
                    other_prefixes[table].add(network)
        for value, origins in _selected_routes(iter(rows)):
            try:
                target = RouteNextHopRef.model_validate({
                    **value, "kind": "RIB_NEXT_HOP", "observer": observation.device.upper(),
                })
            except ValidationError:
                continue
            source = archived_cli_source(
                observation.observation_id, stdout.digest,
                ((line.start, line.end) for line in origins),
            )
            append(target.out_interface, "", {}, origins)
            relation = RelationInput(
                case_id=observation.case_id, relation_type=NetworkRelationType.ROUTE_NEXT_HOP,
                source_object=(
                    ObjectRef(object_type=ObjectType.INTERFACE, identity={
                        "device": observation.device, "name": target.out_interface,
                    }) if target.out_interface else device
                ),
                target_object=target, material=source,
            )
            candidate = {}
            support = source
            if target.next_hop and not target.out_interface:
                hop = ip_address(target.next_hop)
                matches = [(network, info, basis) for network, info, basis in connected[target.routing_context]
                           if hop in network]
                if len(matches) == 1 and not any(
                    hop in other and other.prefixlen >= matches[0][0].prefixlen
                    for other in other_prefixes[target.routing_context]
                ):
                    network, info, basis = matches[0]
                    candidate["connected_egress_candidate"] = {
                        "interface": info["out_interface"], "connected_prefix": str(network),
                        "routing_context": target.routing_context,
                    }
                    support = archived_cli_source(observation.observation_id, stdout.digest,
                        ((line.start, line.end) for line in (*origins, *basis)))
            writes.append((relation, candidate, support))
    return tuple(writes)


def scoped_linux_cli_rows(
    observation: ObservationRecord, stdout: RawOutputRef, start: int, end: int, data: bytes,
) -> Iterator[tuple[str | None, str, JsonValue, tuple[Line, ...]]]:
    """Read positive Linux facts only from one already authorized contiguous slice."""
    request = observation.request
    if (
        request is None or not observation.matches_request(request) or request.operation != READ_CLI
        or observation.payload.get("cli_status") in {"COMMAND_ERROR", "EMPTY_OUTPUT"}
        or observation.status is not ObservationStatus.SUCCEEDED
        or observation.payload.get("platform") not in {"ctbench-ip", "linux"}
        or stdout.stream != "stdout" or not 0 <= start < end <= stdout.captured_bytes
        or len(data) != end - start or end > _MAX_INPUT_BYTES
    ):
        return
    command = request.args.get("command")
    if not isinstance(command, str) or observation.payload.get("executed_command") != command:
        return
    complete = (
        end == stdout.captured_bytes and stdout.capture_complete is True
        and not stdout.truncated and not observation.truncated
    )
    lines = _lines(data, complete=complete, offset=start, first_aligned=start == 0)
    if command in {"ip addr", "ip addr show", "ip -4 addr", "ip -6 addr"}:
        yield from _linux_addresses(lines)
    elif match := _NEIGHBOR_COMMAND.fullmatch(command):
        for interface, (value, origins) in _neighbors(lines, match[1]):
            yield interface, "reported_neighbor", value, origins
    elif match := _LINUX_ROUTE.fullmatch(command):
        for route, origins in _linux_routes(lines, match[1], match[2]):
            interface = route.get("out_interface")
            yield interface if isinstance(interface, str) else None, "reported_route", route, origins
