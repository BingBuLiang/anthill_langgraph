"""Positive local topology facts from a bounded, already admitted VRP stdout."""
import re
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from functools import partial
from hashlib import sha256
from ipaddress import IPv4Address, IPv4Network, IPv6Address, ip_address, ip_interface
from itertools import pairwise
from typing import Literal

from pydantic import JsonValue, ValidationError

from anthill.contracts.base import StrictModel
from anthill.contracts.claims import ObjectRef
from anthill.contracts.enums import EvidenceOrigin, ObjectType
from anthill.contracts.errors import ContractViolation
from anthill.contracts.evidence import EvidenceRecord
from anthill.contracts.network import READ_CLI
from anthill.contracts.observations import ObservationRecord, RawOutputRef
from anthill.network.capabilities import VrrpInstanceEntry
from anthill.network.context import canonical_object

PLATFORM = "huawei-vrp-ctbench"
FACT = "vrp_cli_topology"
PARSER_VERSION = "huawei-vrp-cli-topology-v1"
SEMANTIC_VERSION = "local-topology-v1"
_INTERFACE = r"[A-Za-z][A-Za-z0-9._/-]*"
_STATE = r"(?:[*^!]?(?:up|down)|--)(?:\([a-z]+\))?"
_PORT = re.compile(rf"({_INTERFACE})\(([UD])\)")
_CONFIG = re.compile(rf"display current-configuration interface ({_INTERFACE})")
_MAX_STDOUT = 64 * 1024
type ByteRange = tuple[int, int]
type Line = tuple[str, int, int]


class VrpFact(StrictModel):
    object: ObjectRef
    ranges: tuple[ByteRange, ...]
    attributes: dict[str, JsonValue]
    binding: Literal["vrrp_interface", "vlan_interface"] | None = None
    interface: str | None = None
    configured: bool = False


def _object(device: str, kind: ObjectType, **identity: str) -> ObjectRef:
    return ObjectRef(object_type=kind, identity={"device": device, **identity})


def _states(physical: str, protocol: str) -> dict[str, JsonValue]:
    values: dict[str, JsonValue] = {}
    for key, token in (("physical", physical), ("protocol", protocol)):
        if token == "--":
            continue
        state, _, flag = token.partition("(")
        values[f"{key}_state"] = state.lstrip("*^!")
        markers = {"*": "administratively_down", "^": "standby", "!": "fib_overload"}
        if marker := markers.get(state[0]):
            values[f"{key}_marker"] = marker
        else:
            values[f"{key}_marker"] = flag.rstrip(")") or None
    return values


def _interface_table(device: str, lines: Sequence[Line], *, ip_table: bool) -> Iterator[VrpFact]:
    header = r"Interface\s+IP Address/Mask\s+Physical\s+Protocol\s+VPN" if ip_table else (
        r"Interface\s+PHY\s+Protocol\s+InUti\s+OutUti\s+inErrors\s+outErrors"
    )
    row = re.compile(
        rf"({_INTERFACE})\s+" + (r"(\S+)\s+" if ip_table else "")
        + rf"({_STATE})\s+({_STATE})\s+" + (r"(\S+)" if ip_table else r"\S+\s+\S+\s+\d+\s+\d+")
    )
    in_table = False
    for text, start, end in lines:
        if re.fullmatch(header, text):
            in_table = True
        elif in_table and (match := row.fullmatch(text)):
            name, *columns = match.groups()
            physical, protocol = columns[1:3] if ip_table else columns
            values = _states(physical, protocol)
            if ip_table:
                address, vpn = columns[0], columns[-1]
                if address == "unassigned":
                    values["reported_ip_prefix"] = None
                elif "/" in address:
                    try:
                        interface = ip_interface(address)
                    except ValueError:
                        pass
                    else:
                        if vpn == "--":
                            values["reported_ip_prefix"] = str(interface)
                        else:
                            values["ip_addresses"] = [{
                                "address": str(interface), "family": f"ipv{interface.version}",
                                "routing_context": vpn,
                            }]
            yield VrpFact(object=_object(device, ObjectType.INTERFACE, name=name),
                          ranges=((start, end),), attributes=values)


def _vlan_table(device: str, lines: Sequence[Line]) -> Iterator[VrpFact]:
    table = None
    vlan = None
    mode = None
    prefix_range = None
    for text, start, end in lines:
        if re.fullmatch(r"VID\s+Ports", text):
            table = "members"
        elif re.fullmatch(r"VID\s+Type\s+Status\s+Property\s+.+", text):
            table = "status"
        elif table == "status" and (match := re.fullmatch(
            r"(\d{1,4})\s+\S+\s+(enable|disable)\s+.+", text,
        )):
            vid, status = match.groups()
            if 1 <= int(vid) <= 4094:
                yield VrpFact(object=_object(device, ObjectType.VLAN, vlan_id=vid),
                              ranges=((start, end),), attributes={"reported_vlan_status": status})
        elif table == "members" and text and not text.startswith("-"):
            if match := re.fullmatch(r"(\d{1,4})(?:\s+(.*))?", text):
                vid, text = match.groups()
                vlan = vid if 1 <= int(vid) <= 4094 else None
                vlan_range = (start, end)
                mode = None
                if vlan:
                    yield VrpFact(object=_object(device, ObjectType.VLAN, vlan_id=vlan),
                                  ranges=(vlan_range,), attributes={})
                text = text or ""
            if match := re.match(r"(TG|UT):\s*", text):
                mode = {"TG": "tagged", "UT": "untagged"}[match[1]]
                prefix_range = (start, end)
                text = text[match.end():]
            ports = [_PORT.fullmatch(port) for port in text.split()]
            if vlan and mode and prefix_range is not None and ports and all(ports):
                for port in ports:
                    assert port is not None
                    name, status = port.groups()
                    yield VrpFact(
                        object=_object(device, ObjectType.VLAN, vlan_id=vlan),
                        ranges=tuple(dict.fromkeys((vlan_range, prefix_range, (start, end)))),
                        attributes={"tagging": mode, "reported_port_state": {"U": "up", "D": "down"}[status]},
                        binding="vlan_interface", interface=name,
                    )
            elif text:
                mode = None


def _vrrp_fact(
    device: str, name: str, vrid: int, address: IPv4Address | IPv6Address,
    ranges: Sequence[ByteRange], attributes: dict[str, JsonValue], *, configured: bool = False,
) -> VrpFact:
    return VrpFact(
        object=_object(device, ObjectType.VRRP_INSTANCE, interface=name,
                       vrid=str(vrid), family=f"ipv{address.version}"),
        ranges=tuple(dict.fromkeys(ranges)), attributes=attributes,
        binding="vrrp_interface", interface=name, configured=configured,
    )


def _vrrp_blocks(device: str, lines: Sequence[Line]) -> Iterator[VrpFact]:
    fields = {"State": "state", "Virtual IP": "virtual_ip", "PriorityRun": "effective_priority",
              "PriorityConfig": "configured_priority"}
    boundaries = [index for index, (line, _, _) in enumerate(lines) if "| Virtual Router" in line]
    for index, stop in pairwise((*boundaries, len(lines))):
        heading, start, end = lines[index]
        match = re.fullmatch(rf"({_INTERFACE})\s*\|\s*Virtual Router\s+(\d{{1,3}})", heading)
        if match is None:
            continue
        name, vrid_text = match.groups()
        vrid = int(vrid_text)
        if not 1 <= vrid <= 255:
            continue
        values = {}
        for text, a, b in lines[index + 1:stop]:
            key, _, value = text.partition(":")
            if (key := fields.get(key.strip())) is not None:
                values.setdefault(key, []).append((value.strip(), (a, b)))
        if len(values.get("virtual_ip", ())) != 1:
            continue
        virtual_ip, ip_range = values["virtual_ip"][0]
        try:
            address = ip_address(virtual_ip)
        except ValueError:
            continue
        base = ((start, end), ip_range)
        binding = _vrrp_fact(device, name, vrid, address, base, {"virtual_ip": str(address)})
        yield binding
        for name_key in ("state", "effective_priority", "configured_priority"):
            if len(values.get(name_key, ())) != 1:
                continue
            value, location = values[name_key][0]
            if name_key == "state" and value.lower() in {"master", "backup", "initialize", "init"}:
                status = VrrpInstanceEntry(vrid=vrid, interface=name, family=f"ipv{address.version}",
                                           status=value).status
                yield VrpFact(object=binding.object, ranges=(*base, location), attributes={name_key: status})
            elif name_key != "state" and value.isascii() and value.isdecimal() and len(value) <= 3:
                if 0 <= int(value) <= 255:
                    yield VrpFact(object=binding.object, ranges=(*base, location), attributes={name_key: int(value)})


def _interface_config(device: str, name: str, lines: Sequence[Line]) -> Iterator[VrpFact]:
    if not lines or lines[0][0] != f"interface {name}":
        return
    header = lines[0][1:]
    ref = _object(device, ObjectType.INTERFACE, name=name)
    yield VrpFact(object=ref, ranges=(header,), attributes={}, configured=True)
    prefixes = {}
    groups = {}
    priorities = {}
    for text, start, end in lines[1:]:
        if match := re.fullmatch(r"ip address (\S+) (\S+)(?: sub)?", text):
            try:
                prefix = IPv4Network(f"0.0.0.0/{match[2]}").prefixlen
                prefixes[str(ip_interface(f"{match[1]}/{prefix}"))] = (start, end)
            except ValueError:
                continue
        elif match := re.fullmatch(r"vrrp vrid (\d{1,3}) virtual-ip (\S+)", text):
            vrid = int(match[1])
            try:
                address = ip_address(match[2])
            except ValueError:
                continue
            if address.version == 4 and 1 <= vrid <= 255:
                groups.setdefault(vrid, []).append((address, (start, end)))
        elif match := re.fullmatch(r"vrrp vrid (\d{1,3}) priority (\d{1,3})", text):
            if 1 <= int(match[2]) <= 254:
                priorities.setdefault(int(match[1]), []).append((int(match[2]), (start, end)))
    if prefixes:
        yield VrpFact(object=ref, ranges=(header, *prefixes.values()),
                      attributes={"configured_ip_prefixes": list(prefixes)}, configured=True)
    for vrid, addresses in groups.items():
        ranges = (header, *(where for _, where in addresses))
        addresses = list(dict.fromkeys(address for address, _ in addresses))
        binding = _vrrp_fact(
            device, name, vrid, addresses[0], ranges,
            {"configured_virtual_ips": list(map(str, addresses))}, configured=True,
        )
        yield binding
        if len(priorities.get(vrid, ())) == 1:
            priority, where = priorities[vrid][0]
            yield VrpFact(object=binding.object, ranges=(*ranges, where),
                          attributes={"configured_priority": priority}, configured=True)


@dataclass(frozen=True)
class _ReplayParser:
    parse: Callable[[str, Sequence[Line]], Iterator[VrpFact]]
    seals_local_facts: bool = False


# One parser registry drives selection, current fact sealing, and the preview.
_REPLAY_PARSERS = {
    "display interface brief": _ReplayParser(partial(_interface_table, ip_table=False), True),
    "display ip interface brief": _ReplayParser(partial(_interface_table, ip_table=True), True),
    "display vlan": _ReplayParser(_vlan_table),
    "display vrrp verbose": _ReplayParser(_vrrp_blocks),
}


def seals_local_vrp_facts(command: object) -> bool:
    parser = _REPLAY_PARSERS.get(command) if isinstance(command, str) else None
    return parser is not None and parser.seals_local_facts


def vrp_replay_projection(
    platform: str | None, command: str,
) -> Literal[
    "NORMALIZED_FACTS_POSSIBLE", "STRUCTURE_ONLY_POSSIBLE", "ARCHIVE_ONLY", "UNATTESTED_PLATFORM",
]:
    """Describe parser eligibility, without opening captures or making factual claims."""
    if platform != PLATFORM:
        return "UNATTESTED_PLATFORM"
    if seals_local_vrp_facts(command):
        return "NORMALIZED_FACTS_POSSIBLE"
    if command in _REPLAY_PARSERS or _CONFIG.fullmatch(command):
        return "STRUCTURE_ONLY_POSSIBLE"
    return "ARCHIVE_ONLY"


def parse_vrp_topology(device: str, command: str, stdout: bytes) -> tuple[VrpFact, ...]:
    """Parse explicit local fields and bindings, using offsets into the supplied bytes."""
    if not 0 < len(stdout) <= _MAX_STDOUT:
        return ()
    lines = []
    offset = 0
    for line in stdout.splitlines(keepends=True):
        end = offset + len(line)
        try:
            lines.append((line.decode().strip(), offset, end))
        except UnicodeDecodeError:
            return ()
        offset = end
    if parser := _REPLAY_PARSERS.get(command):
        return tuple(parser.parse(device, lines))
    if match := _CONFIG.fullmatch(command):
        if any(line.strip() and not line.startswith((b" ", b"\t"))
               for line in stdout.splitlines()[1:]):
            return ()
        return tuple(_interface_config(device, match[1], lines))
    return ()


def vrp_stdout(observation: ObservationRecord) -> RawOutputRef | None:
    """Only a matched, complete stdout from the admitted scoped command can carry facts."""
    request = observation.request
    if (
        request is None or not observation.matches_request(request)
        or observation.operation != READ_CLI or observation.payload.get("platform") != PLATFORM
        or observation.payload.get("executed_command") != request.args.get("command")
        or observation.status != "SUCCEEDED" or observation.truncated
        or observation.normalization_status != "READY"
        or observation.raw_archive_status != "AVAILABLE"
    ):
        return None
    if match := _CONFIG.fullmatch(str(request.args.get("command"))):
        projection = observation.payload.get("capture_projection")
        if not isinstance(projection, dict) or projection.get("interface") != match[1]:
            return None
    return next((raw for raw in observation.raw_output_refs if raw.stream == "stdout"
                 and raw.capture_complete is True and not raw.truncated
                 and 0 < raw.captured_bytes <= _MAX_STDOUT), None)


def vrp_fact_digest(fact: VrpFact) -> str:
    return sha256(fact.model_dump_json().encode()).hexdigest()


def vrp_facts(observation: ObservationRecord) -> dict[str, VrpFact]:
    raw = vrp_stdout(observation)
    entries = observation.payload.get(FACT)
    if raw is None or not isinstance(entries, list):
        return {}
    facts = {}
    for entry in entries:
        try:
            fact = VrpFact.model_validate(entry)
            canonical_object(fact.object)
            if fact.interface is not None:
                canonical_object(_object(observation.device, ObjectType.INTERFACE, name=fact.interface))
        except (ValidationError, ContractViolation):
            continue
        if (
            fact.object.identity.get("device") == observation.device
            and fact.ranges and all(0 <= start < end <= raw.captured_bytes for start, end in fact.ranges)
        ):
            facts[f"ev:{observation.observation_id}:vrp:{vrp_fact_digest(fact)}"] = fact
    return facts


def vrp_evidence_fact(
    evidence: EvidenceRecord, observation: ObservationRecord, facts: dict[str, VrpFact],
) -> VrpFact | None:
    fact = facts.get(evidence.evidence_id)
    if (
        fact is None or evidence.case_id != observation.case_id
        or evidence.observation_id != observation.observation_id or evidence.capability != READ_CLI
        or evidence.parser_version != PARSER_VERSION or evidence.semantic_model_version != SEMANTIC_VERSION
        or evidence.fact.get("kind") != FACT
        or evidence.origin != (EvidenceOrigin.EXPLICIT_CONFIG if fact.configured else EvidenceOrigin.OBSERVED_STATE)
    ):
        return None
    raw = vrp_stdout(observation)
    if raw and evidence.fact == {
        **fact.model_dump(mode="json"), "kind": FACT, "stdout_digest": raw.digest,
    }:
        return fact
    return None


def scoped_vrrp_runtime(
    observation: ObservationRecord, stdout: RawOutputRef, start: int, end: int, data: bytes,
) -> Iterator[tuple[ObjectRef, dict[str, JsonValue], tuple[ByteRange, ...]]]:
    """Read a complete positive verbose VRRP block inside cited stdout, never a RIB."""
    if (
        vrp_stdout(observation) != stdout or observation.request is None
        or observation.request.args.get("command") != "display vrrp verbose"
        or not 0 <= start < end <= stdout.captured_bytes or len(data) != end - start
    ):
        return
    lines: list[Line] = []
    offset = start
    for index, raw_line in enumerate(data.splitlines(keepends=True)):
        after = offset + len(raw_line)
        if index or start == 0:
            if raw_line.endswith((b"\r", b"\n")) or after == stdout.captured_bytes:
                try:
                    lines.append((raw_line.decode().strip(), offset, after))
                except UnicodeDecodeError:
                    return
        offset = after
    boundaries = [i for i, (line, _, _) in enumerate(lines) if "| Virtual Router" in line]
    if end == stdout.captured_bytes:
        boundaries.append(len(lines))
    for lo, hi in pairwise(boundaries):
        block = lines[lo:hi]
        facts = tuple(_vrrp_blocks(observation.device, block))
        if not facts:
            continue
        values: dict[str, JsonValue] = {}
        ranges: list[ByteRange] = []
        for fact in facts:
            values.update(fact.attributes)
            ranges.extend(fact.ranges)
        for label, name in (("Virtual MAC", "virtual_mac"), ("Master IP", "master_ip")):
            matches = [(value.strip(), (a, b)) for line, a, b in block
                       if (parts := line.partition(":"))[0].strip() == label
                       for value in (parts[2],)]
            if len(matches) != 1:
                continue
            val, where = matches[0]
            try:
                if name == "master_ip":
                    address = ip_address(val)
                    if facts[0].object.identity["family"] != f"ipv{address.version}":
                        continue
                    values[name] = str(address)
                elif re.fullmatch(
                    r"(?:[0-9A-Fa-f]{4}-){2}[0-9A-Fa-f]{4}|(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}",
                    val,
                ):
                    values[name] = re.sub(r"[:-]", "", val.lower())
                else:
                    continue
            except ValueError:
                continue
            ranges.append(where)
        yield facts[0].object, values, tuple(dict.fromkeys(ranges))
