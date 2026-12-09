"""Extract bounded local topology clues from already archived read-only CLI."""

import re
from collections import defaultdict
from collections.abc import Iterable, Iterator
from ipaddress import ip_address, ip_interface, ip_network
from typing import NamedTuple

from pydantic import JsonValue, ValidationError

from anthill.contracts.claims import ObjectRef
from anthill.contracts.enums import ObjectType, ObservationStatus
from anthill.contracts.network import READ_CLI
from anthill.contracts.observations import ObservationRecord, RawOutputRef
from anthill.contracts.relations import (
    RelationOrigin,
    RouteHintItem,
    RouteHintValue,
    TopologySource,
)
from anthill.network.context import ObservedAttributes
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


def _selected_routes(rows: Iterator[SourcedRow]) -> Iterator[tuple[str | None, str, list[SourcedRow]]]:
    by_prefix: dict[tuple[str, str], list[SourcedRow]] = defaultdict(list)
    for row in rows:
        by_prefix[(str(row[0]["routing_context"]), str(row[0]["prefix"]))].append(row)
    ranked = sorted(by_prefix.values(), key=lambda group: (
        not str(group[0][0]["prefix"]).endswith("/0"), all("next_hop" in row[0] for row in group),
    ))
    destinations: dict[tuple[str | None, str], list[SourcedRow]] = defaultdict(list)
    remaining = _MAX_ROUTE_HINTS
    for group in ranked:
        if len(group) > remaining:
            continue
        for fields, sources in group:
            interface = fields.get("out_interface")
            key = (interface if isinstance(interface, str) else None, str(fields["routing_context"]))
            destinations[key].append((fields, sources))
        remaining -= len(group)
        if not remaining:
            break
    for (interface, table), entries in destinations.items():
        yield interface, f"route_hints:{table}", entries


def scoped_public_ipv4_route(
    observation: ObservationRecord, stdout: RawOutputRef, data: bytes,
    ranges: Iterable[tuple[int, int]], expected: RouteHintValue,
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


def extract_cli_topology(
    observation: ObservationRecord, archive: RawOutputStore,
) -> tuple[ObservedAttributes, ...]:
    """Return attribute writes for the canonical pool, with no separate Evidence rows."""
    request = observation.request
    if (
        request is None or not observation.matches_request(request) or request.operation != READ_CLI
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
    neigh = _NEIGHBOR_COMMAND.fullmatch(command) if linux else None
    linux_route = _LINUX_ROUTE.fullmatch(command) if linux else None
    vrp = re.fullmatch(r"display ip routing-table(?: vpn-instance ([\w.-]+))?", command) if (
        platform in {"ctbench-display", VRP_REPLAY_PLATFORM, "vrp"}
    ) else None
    ios = re.fullmatch(r"show ip route(?: vrf ([\w.-]+))?", command) if (
        platform in {"ctbench-show", "ios", "ios-xe"}
    ) else None
    if not (addr or wide_interfaces or neigh or linux_route or vrp or ios):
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

    if addr:
        for name, field, value, origins in _linux_addresses(lines):
            append(name, field, value, origins)
    elif wide_interfaces:
        for name, field, value, origins in _wide_interfaces(lines):
            append(name, field, value, origins)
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
        for name, field, entries in _selected_routes(rows):
            for value, origins in entries:
                try:
                    normalized = RouteHintValue.model_validate(value)
                except ValidationError:
                    # An unrepresentable parser row is not a failed raw
                    # observation and must not cancel valid sibling rows.
                    continue
                source = archived_cli_source(
                    observation.observation_id, stdout.digest,
                    ((line.start, line.end) for line in origins),
                )
                item = RouteHintItem(value=normalized, sources=(source,))
                append(name, field, [item.model_dump(mode="json", exclude_none=True)], origins)
    return tuple(writes)


def scoped_linux_cli_rows(
    observation: ObservationRecord, stdout: RawOutputRef, start: int, end: int, data: bytes,
) -> Iterator[tuple[str | None, str, JsonValue, tuple[Line, ...]]]:
    """Read positive Linux facts only from one already authorized contiguous slice."""
    request = observation.request
    if (
        request is None or not observation.matches_request(request) or request.operation != READ_CLI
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
