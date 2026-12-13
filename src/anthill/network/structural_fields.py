"""Parse interface, route and VRRP fields without granting graph or evidence authority."""

import re
from ipaddress import ip_address, ip_interface

from pydantic import JsonValue

from anthill.network.read_types import ObjectType
from anthill.evidence.observation_records import ObservationRecord
from anthill.topology.relations import RouteObservation, TopologyObjectRef, TopologySource
from anthill.network.cli_topology import source_locator

_ROUTES = {"reported_route", "observed_route"}
VRRP_ALIASES = {
    "vrrp_vrid": "vrid", "vrid": "vrid", "vrrp_family": "family", "family": "family",
    "vrrp_state": "state", "reported_vrrp_state": "state", "state": "state",
    "vip": "virtual_ip", "virtual_ip": "virtual_ip", "vrrp_virtual_ip": "virtual_ip",
    "vrrp_virtual_address": "virtual_ip", "master_ip": "master_ip", "vrrp_master_ip": "master_ip",
    "virtual_mac": "virtual_mac", "vrrp_virtual_mac": "virtual_mac",
    "priorityrun": "effective_priority", "priorityconfig": "configured_priority",
    "priority_run": "effective_priority", "vrrp_priority": "effective_priority",
    "effective_priority": "effective_priority", "configured_priority": "configured_priority",
}
VRRP_SIGNAL = frozenset(key for key in VRRP_ALIASES if "vrrp" in key) | {
    "vip", "virtual_ip", "master_ip", "virtual_mac", "priority_run",
}


def normalized_mac(value: JsonValue) -> str | None:
    if not isinstance(value, str) or not re.fullmatch(
        r"(?:[0-9A-Fa-f]{4}-){2}[0-9A-Fa-f]{4}|(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}", value,
    ):
        return None
    return re.sub(r"[:-]", "", value.lower())


def address_fields(value: JsonValue) -> dict[str, str] | None:
    values = {"address": value} if isinstance(value, str) else value
    if not isinstance(values, dict) or set(values) - {
        "address", "family", "address_scope", "routing_context",
    }:
        return None
    address = values.get("address")
    if not isinstance(address, str) or "/" not in address:
        return None
    try:
        interface = ip_interface(address)
    except ValueError:
        return None
    family = f"ipv{interface.version}"
    if "family" in values and (
        not isinstance(indicated := values["family"], str) or indicated.casefold() != family
    ):
        return None
    parsed = {"address": str(interface), "family": family}
    if "address_scope" in values:
        if not isinstance(scope := values["address_scope"], str):
            return None
        parsed["address_scope"] = scope.casefold()
    if "routing_context" in values:
        if not isinstance(context := values["routing_context"], str) or not context:
            return None
        parsed["routing_context"] = context
    return parsed


def matches_address(wanted: dict[str, str], offered: JsonValue) -> bool:
    material = address_fields(offered)
    return material is not None and all(material.get(key) == value for key, value in wanted.items())


def vrrp_value(field: str, value: object) -> str | int | None:
    if field in {"virtual_ip", "master_ip"} and isinstance(value, str):
        try:
            return str(ip_address(value))
        except ValueError:
            return None
    if field == "virtual_mac":
        return normalized_mac(value) if isinstance(value, str) else None
    if field == "state" and isinstance(value, str):
        value = value.casefold()
        return {"master": "MASTER", "backup": "BACKUP", "init": "INITIALIZE",
                "initialize": "INITIALIZE"}.get(value)
    if field == "family" and isinstance(value, str):
        return {"ipv4": "ipv4", "ipv6": "ipv6"}.get(value.casefold())
    if field in {"vrid", "effective_priority", "configured_priority"}:
        candidate = value
        if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 3:
            candidate = int(value)
        if type(candidate) is int and (1 if field == "vrid" else 0) <= candidate <= 255:
            return candidate
    return None


def vrrp_identity(name: str | None, identity: dict[str, str]) -> dict[str, str]:
    """Normalize provided qualifiers; a partial locator is never a graph identity."""
    if identity.keys() - {"device", "interface", "vrid", "family", "vrf", "virtual_ip"}:
        raise ValueError("unknown VRRP identity qualifier")
    values = {key: value.strip() for key, value in identity.items()}
    if not all(values.values()):
        raise ValueError("blank VRRP identity qualifier")
    values["device"] = values["device"].upper()
    for field in ("vrid", "family", "virtual_ip"):
        if field in values:
            value = vrrp_value(field, values[field])
            if value is None:
                raise ValueError("invalid VRRP identity qualifier")
            values[field] = str(value)
    if (vip := values.get("virtual_ip")) and "family" in values:
        if values["family"] != f"ipv{ip_address(vip).version}":
            raise ValueError("conflicting VRRP address family")
    if name is not None:
        interface = name.strip()
        if composite := re.fullmatch(r"(.+)/VRID([^/]*)", interface, re.IGNORECASE):
            interface = composite[1].strip()
            vrid = vrrp_value("vrid", composite[2])
            if vrid is None or values.setdefault("vrid", str(vrid)) != str(vrid):
                raise ValueError("conflicting or invalid VRRP ID")
        if not interface or values.setdefault("interface", interface) != interface:
            raise ValueError("conflicting interface")
    return values


def route_label(key: str) -> str | None:
    return key.lower() if key.lower() in _ROUTES else None


def reported_route(node: TopologyObjectRef, value: JsonValue) -> RouteObservation:
    if not isinstance(value, dict) or node.object_type != ObjectType.INTERFACE:
        raise ValueError("a single reported route must use its actual egress interface")
    fields = dict(value)
    if "interface" in fields:
        interface = fields.pop("interface")
        if fields.setdefault("out_interface", interface) != interface:
            raise ValueError("conflicting route egress fields")
    # This is the only candidate view admitted by the scoped rule. No
    # assumption enters the topology until the actual cited Public header
    # and row independently prove this routing context.
    fields.setdefault("routing_context", "default")
    route = RouteObservation.model_validate(fields)
    if route.out_interface != node.identity.get("name"):
        raise ValueError("route egress and subject disagree")
    return route


def relation_parameters(
    attributes: dict[str, JsonValue] | None,
    facts: dict[str, tuple[JsonValue, set[str]]], aliases: dict[str, str] | None = None,
) -> dict[str, tuple[JsonValue, set[str]]] | None:
    parameters = {}
    for raw_key, raw in (attributes or {}).items():
        key = (aliases or {}).get(raw_key, raw_key)
        if key not in facts:
            return None
        expected, support = facts[key]
        if key in {"via_vip", "vrid", "virtual_mac", "vrrp_state"}:
            value = vrrp_value({"via_vip": "virtual_ip", "vrrp_state": "state"}.get(key, key), raw)
        elif key == "next_hop":
            try:
                value = str(ip_address(raw)) if isinstance(raw, str) else None
            except ValueError:
                value = None
        elif key == "next_hop_mac":
            value = normalized_mac(raw)
        else:
            value = raw
        if not support or value is None or value != expected:
            return None
        normalized = (
            ":".join(value[i:i + 2] for i in range(0, 12, 2))
            if key in {"virtual_mac", "next_hop_mac"} and isinstance(value, str) else value
        )
        parameters[key] = normalized, support
    return parameters


def complete_address_capture(entry: TopologySource, roots: dict[str, ObservationRecord]) -> bool:
    # Existing Linux full-address output produces a collection. VRP brief
    # rows and family-limited commands establish members, not that list.
    locators = [source_locator(ref) for ref in entry.refs]
    if any(where is None for where in locators):
        return False
    captures = {(where[0], where[1]) for where in locators if where is not None}
    if len(captures) != 1:
        return False
    [(observation, digest)] = captures
    row = roots.get(observation)
    return bool(
        row and row.request and row.request.args.get("command") in {"ip addr", "ip addr show"}
        and row.payload.get("platform") in {"ctbench-ip", "linux"} and not row.truncated
        and any(raw.stream == "stdout" and raw.digest == digest and raw.capture_complete
                and not raw.truncated for raw in row.raw_output_refs)
    )
