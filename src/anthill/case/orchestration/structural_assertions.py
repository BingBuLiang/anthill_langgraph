"""Admit one Scoping discovery into the existing Case topology transaction."""

from collections import defaultdict
from collections.abc import Callable, Collection, Iterator
from ipaddress import ip_address, ip_interface, ip_network
import re
from typing import TYPE_CHECKING

from pydantic import JsonValue, ValidationError

from anthill.contracts.claims import ObjectRef
from anthill.contracts.enums import CaseStatus, ObjectType, ObservationStatus
from anthill.contracts.errors import ContractViolation, PermissionDenied, UnsupportedCapability
from anthill.contracts.observations import ObservationRecord, RawOutputRef
from anthill.contracts.relations import (
    NetworkRelationType, OpenTopologyObject, OpenTopologyRelation, RelationOrigin,
    SourcedRouteObservation, RouteNextHopRef, RouteObservation, TopologyNode, TopologyObjectRef, TopologyProducer,
    TopologySource, TopologyValidation, require_relation_endpoints, topology_domain_label,
)
from anthill.contracts.scopes import InvestigationScope
from anthill.contracts.topology_update import StructuralAssertion
from anthill.evidence.ledger import source_observation_ids
from anthill.network.cli_topology import (
    SCOPED_ROUTE_RULE, archived_cli_source, scoped_linux_cli_rows, source_locator,
)
from anthill.network.context import canonical_object, semantic_attributes, update_attributes
from anthill.network.objects import IncompleteObjectIdentity
from anthill.network.topology_query import material_anchor, object_within_devices
from anthill.network.vrp_topology import interface_state, scoped_vrrp_runtime, vrp_evidence_fact, vrp_facts, vrp_stdout

if TYPE_CHECKING:
    from anthill.case.evidence_access import EvidenceAccess
    from anthill.case.orchestration.session import DiagnosisSession
    from anthill.infrastructure.storage.sqlite_store import DomainTransaction

_ROUTES = {"reported_route", "observed_route"}
# Host-controlled keys, including current consumers' identity/address/path vocabulary.
_RESERVED_ATTRIBUTES = frozenset("""
    id ref device reporter reported_device owner kind type object object_type identity name local_id
    source target source_id target_id origin refs basis_refs scope status version verified validation
    confidence producer sources attribute_sources authority authorization permissions acl
    reaches_target reachability path connectivity neighbor adjacency interface vrf family
""".split())
_KNOWN_ATTRIBUTES = frozenset("""
    ip_address ip_addresses reported_ip_prefix reported_neighbors physical_state protocol_state
    physical_marker protocol_marker reported_vlan_status reported_vrrp_state vrrp_state
    state effective_priority configured_priority tagging reported_port_state
    configured_ip_prefixes configured_virtual_ips
    vip virtual_ip virtual_mac priority reported_priority master_ip backup_ip admin_state
    link_state addresses address routing_context member_ports link_type
""".split())
_NON_RELATIONS = {"related", "related_to", "association", "connection", "linked", "open"}
_HARD_SOURCE_ERRORS = {
    "DIAGNOSIS_READ_SCOPE_CHANGED", "TOPOLOGY_CONTEXT_CHANGED", "MODEL_CASE_CONTEXT_CHANGED",
    "DIAGNOSIS_READ_EVIDENCE_CHANGED", "EVIDENCE_ACCESS_DEADLINE", "SCOPING_DEADLINE",
    "RAW_OUTPUT_ARCHIVE_FAILED", "TOPOLOGY_SOURCE_ARCHIVE_CHANGED",
}

type Window = tuple[ObservationRecord, RawOutputRef, int, int, bytes]


def _failure(
    status: str, code: str, field: str, detail: str | None = None,
) -> dict[str, JsonValue]:
    return {"status": status, "code": code, "field_path": field,
            **({"detail": detail} if detail is not None else {})}



_VRRP_ALIASES = {
    "vrrp_vrid": "vrid", "vrid": "vrid", "vrrp_family": "family", "family": "family",
    "vrrp_state": "state", "reported_vrrp_state": "state", "state": "state",
    "vip": "virtual_ip", "virtual_ip": "virtual_ip", "vrrp_virtual_ip": "virtual_ip",
    "vrrp_virtual_address": "virtual_ip", "master_ip": "master_ip", "vrrp_master_ip": "master_ip",
    "virtual_mac": "virtual_mac", "vrrp_virtual_mac": "virtual_mac",
    "priorityrun": "effective_priority", "priorityconfig": "configured_priority",
    "priority_run": "effective_priority", "vrrp_priority": "effective_priority",
    "effective_priority": "effective_priority", "configured_priority": "configured_priority",
}
_VRRP_SIGNAL = frozenset(key for key in _VRRP_ALIASES if "vrrp" in key) | {
    "vip", "virtual_ip", "master_ip", "virtual_mac", "priority_run",
}
_NETWORK_VALUE_FIELDS = {
    "ip_address", "ip_addresses", "mac_address", "default_gateway", "connected_subnet", "oper_state",
}
_NEXT_HOP_LABELS = {"default_route_next_hop", "default_route_via", "route_next_hop", "next_hop_is"}
_INTERFACE_PART_FIELDS = {
    "INTERFACE_ADDRESS": {"ip_address", "ip_addresses"},
    "INTERFACE_MAC": {"mac_address"},
    "INTERFACE_STATE": {
        "oper_state", "admin_state", "physical_state", "protocol_state",
        "physical_marker", "protocol_marker", "phy", "physical", "protocol",
    },
    "VRRP_INSTANCE": _VRRP_ALIASES.keys(),
}


def independent_assertion_parts(item: StructuralAssertion) -> Iterator[tuple[str, StructuralAssertion]]:
    """Split only known field ownership groups; never decompose a routing or VRRP record."""
    attrs = item.attributes or {}
    if not attrs:
        return
    subject = item.subject
    if item.kind == "relation":
        if item.relation != "has_interface" or not item.target or len(item.subject.split()) != 1:
            return
        subject = item.target
    elif sum(bool(attrs.keys() & fields) for fields in _INTERFACE_PART_FIELDS.values()) <= 1:
        return
    for fact, fields in _INTERFACE_PART_FIELDS.items():
        chosen = {key: value for key, value in attrs.items() if key in fields}
        if chosen:
            yield fact, item.model_copy(update={
                "subject": subject, "target": None, "relation": None, "attributes": chosen,
            })


def _mac(value: JsonValue) -> str | None:
    if not isinstance(value, str) or not re.fullmatch(
        r"(?:[0-9A-Fa-f]{4}-){2}[0-9A-Fa-f]{4}|(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}", value,
    ):
        return None
    return re.sub(r"[:-]", "", value.lower())


def _address_fields(value: JsonValue) -> dict[str, str] | None:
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


def _matches_address(wanted: dict[str, str], offered: JsonValue) -> bool:
    material = _address_fields(offered)
    return material is not None and all(material.get(key) == value for key, value in wanted.items())


def _vr_value(field: str, value: object) -> str | int | None:
    if field in {"virtual_ip", "master_ip"} and isinstance(value, str):
        try:
            return str(ip_address(value))
        except ValueError:
            return None
    if field == "virtual_mac":
        return _mac(value) if isinstance(value, str) else None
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


def _citation_segments(windows: Collection[Window]) -> Iterator[Window]:
    """Merge only contiguous/overlapping bytes of one cited archive identity."""
    grouped = defaultdict(list)
    for window in windows:
        grouped[(window[0].observation_id, window[1].digest)].append(window)
    for pieces in grouped.values():
        prior = None
        for row, raw, start, end, data in sorted(pieces, key=lambda item: item[2:4]):
            if prior is None or start > prior[3]:
                if prior is not None:
                    yield prior
                prior = (row, raw, start, end, data)
            elif end > prior[3]:
                prior = (row, raw, prior[2], end, prior[4] + data[prior[3] - start:])
        if prior is not None:
            yield prior


def _owner(ref: TopologyObjectRef) -> str:
    return ref.identity.get("device", ref.identity.get("reporter", "")).upper()


def _token(text: str, value: str) -> bool:
    return bool(value and re.search(
        rf"(?<![A-Za-z0-9_./:-]){re.escape(value)}(?![A-Za-z0-9_./:-])", text, re.I,
    ))


def _source_lines(window: Window) -> list[str]:
    row, raw, start, end, data = window
    lines = data.splitlines(keepends=True)
    if start and lines:
        lines = lines[1:]  # cannot prove the boundary before this window
    if lines and (end != raw.captured_bytes or not raw.capture_complete or row.truncated) and not (
        lines[-1].endswith(b"\n")
    ):
        lines.pop()
    out = (line.decode("utf-8", errors="replace").strip() for line in lines if line.strip())
    return [line for line in out if not re.search(
        r"(?i)^(?:[<\[]|error\b|failed\b|unrecognized\b|invalid\b)|"
        r"\b(?:does not exist|not found|no such)\b", line,
    )]


def _locator(subject: str) -> TopologyObjectRef:
    """Resolve explicit network names only. Never infer an owner from a substring."""
    parts = subject.split()
    device = parts[0]
    if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", device):
        raise ValueError("invalid device")
    if len(parts) == 1:
        return canonical_object(ObjectRef(object_type=ObjectType.DEVICE, identity={"device": device}))
    identity = {"device": device}
    match = re.fullmatch(
        r"(?:interface )?(\S+) vrrp (?:group |vrid )?(\d+)(?: (ipv[46]))?"
        r"(?: vip (\S+))?(?: vrf (\S+))?", " ".join(parts[1:]), re.I,
    )
    if match:
        interface, vrid, family, vip, vrf = match.groups()
        identity.update({k: v for k, v in (
            ("vrid", vrid), ("family", family), ("virtual_ip", vip), ("vrf", vrf),
        ) if v})
        return _vrrp_locator(interface, identity)
    scope = {}
    if len(parts) == 5 and parts[3].casefold() == "on":
        scope["remote_label"] = parts.pop()
        parts.pop()
    if len(parts) != 3 or len(parts[2].encode()) > 128:
        raise ValueError("specify device, object type and name")
    domain = topology_domain_label(parts[1])
    name = parts[2]
    if (kind := ObjectType.__members__.get(domain.upper())) is None:
        return OpenTopologyObject(
            object_type="OPEN", domain_type=domain, identity={"device": device, "local_id": name}, scope=scope,
        )
    if scope:
        raise ValueError("ambiguous remote owner")
    if kind is ObjectType.VRRP_INSTANCE:
        return _vrrp_locator(name, identity)
    if kind is ObjectType.DEVICE:
        if name.upper() != device.upper():
            raise ValueError("conflicting device locator")
    else:
        primary = {
            ObjectType.VLAN: "vlan_id", ObjectType.BGP_PEER: "peer",
            ObjectType.IP_ROUTE: "prefix", ObjectType.BGP_ROUTE: "prefix",
            ObjectType.ROUTING_POLICY: "policy_name", ObjectType.ROUTE_MAP_ENTRY: "policy_name",
        }.get(kind, "name")
        identity[primary] = name
    return canonical_object(ObjectRef(object_type=kind, identity=identity))


def _vrrp_locator(name: str | None, identity: dict[str, str]) -> ObjectRef:
    """Normalize provided qualifiers; a partial locator is never a graph identity."""
    if identity.keys() - {"device", "interface", "vrid", "family", "vrf", "virtual_ip"}:
        raise ValueError("unknown VRRP identity qualifier")
    values = {key: value.strip() for key, value in identity.items()}
    if not all(values.values()):
        raise ValueError("blank VRRP identity qualifier")
    values["device"] = values["device"].upper()
    for field in ("vrid", "family", "virtual_ip"):
        if field in values:
            value = _vr_value(field, values[field])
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
            vrid = _vr_value("vrid", composite[2])
            if vrid is None or values.setdefault("vrid", str(vrid)) != str(vrid):
                raise ValueError("conflicting or invalid VRRP ID")
        if not interface or values.setdefault("interface", interface) != interface:
            raise ValueError("conflicting interface")
    ref = ObjectRef(object_type=ObjectType.VRRP_INSTANCE, identity=values)
    return canonical_object(ref) if "virtual_ip" not in values and (
        {"interface", "vrid", "family"} <= values.keys()
    ) else ref


def _mentions(ref: TopologyObjectRef, line: str, *, existence: bool) -> bool:
    if isinstance(ref, OpenTopologyObject):
        kind = r"[-_\s]+".join(map(re.escape, ref.domain_type.split("_")))
        return _token(line, ref.identity["local_id"]) and (
            not existence or re.search(rf"(?<!\w){kind}(?!\w)", line, re.I) and all(
                _token(line, value) for value in ref.scope.values()
            )
        )
    if ref.object_type == ObjectType.DEVICE:
        return _token(line, _owner(ref))
    local = tuple(value for key, value in ref.identity.items() if key not in {"device", "reporter"})
    return bool(local) and all(_token(line, value) for value in local)


def _route_label(key: str) -> str | None:
    return key.lower() if key.lower() in _ROUTES else None


def _route(node: TopologyObjectRef, value: JsonValue) -> RouteObservation:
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


def commit_structural_assertion(
    session: "DiagnosisSession", item: StructuralAssertion, *,
    access: "EvidenceAccess | None", delivered_evidence: Collection[str],
    visible_refs: Collection[str], devices: frozenset[str],
    permits: Callable[[ObservationRecord], bool], delegation_id: str,
    invocation: str, tool_call_id: str, item_index: int, material_cache: dict,
    advance_footprint: Callable[[tuple[ObservationRecord, ...]], InvestigationScope] | None = None,
    bind_visible_version: Callable[[str], str] | None = None,
    component: str | None = None,
    interface_owner: str | None = None,
) -> dict[str, JsonValue]:
    """Evaluate an independently typed item; only successful graph deltas reach CAS."""
    if session.store is None:
        raise ContractViolation("TOPOLOGY_STORE_UNAVAILABLE")
    session.require_current_model_context()
    original = session.network_context
    graph = original.model_copy(deep=True)
    before_case, before_scope, before_epochs = session.case, session.scope, session.epochs
    before_raw = session.allow_model_raw_output
    roots = {row.observation_id: row for row in session.committed_observations}
    active = {row.evidence_id: row for row in session.ledger.active_for_case(graph.case_id)}
    known = session.inventory.devices
    snapshots: dict[str, tuple[str, ...]] = {}
    windows: dict[str, tuple[Window, ...]] = {}
    producer = TopologyProducer(
        actor=access.actor if access is not None else f"diagnosis.scoping:{delegation_id}",
        delegation_id=delegation_id, invocation=invocation, tool_call_id=tool_call_id, index=item_index,
    )

    def current(row: ObservationRecord | None) -> bool:
        return (
            row is not None and row.case_id == graph.case_id and row.status is ObservationStatus.SUCCEEDED
            and row.error_code is None and row.device.upper() in devices and permits(row)
            and (row.payload.get("config_epoch"), row.payload.get("state_epoch"))
            == (before_epochs.config_epoch, before_epochs.state_epoch)
            and bool(before_epochs.config_epoch and before_epochs.state_epoch)
        )

    def real_device(device: str) -> bool:
        try:
            ip_address(device)
        except ValueError:
            return (device in known and device in devices and before_case.task.can_read(device)
                    and device not in {"UNKNOWN", "UNRESOLVED"} and not device.startswith("UNRESOLVED_"))
        return False

    def locate(subject: str) -> TopologyObjectRef:
        if subject.startswith("topology:"):
            if "@" in subject and bind_visible_version is not None:
                subject = bind_visible_version(subject)
            if subject not in visible_refs or subject not in original.nodes:
                raise IncompleteObjectIdentity(ObjectType.DEVICE, frozenset({"visible_ref"}))
            ref = original.nodes[subject].object
            if not object_within_devices(ref, devices, known_devices=known) or not real_device(_owner(ref)):
                raise IncompleteObjectIdentity(ObjectType.DEVICE, frozenset({"observed_owner"}))
            return ref
        parts = subject.split()
        if len(parts) == 2 and real_device(parts[0].upper()):
            device, name = parts
            # This shorthand reuses an existing object only. It never creates an
            # interface or guesses a type, routing context, or remote owner.
            matches = [
                row.object for ref in visible_refs if (row := original.nodes.get(ref)) is not None
                and _owner(row.object) == device.upper()
                and object_within_devices(row.object, devices, known_devices=known)
                and any(row.object.identity.get(key) == name for key in ("name", "local_id"))
            ]
            if len(matches) == 1:
                return matches[0]
            raise ValueError("nonunique or unavailable local object name")
        ref = _locator(subject)
        if not real_device(_owner(ref)):
            raise IncompleteObjectIdentity(ObjectType.DEVICE, frozenset({"observed_owner"}))
        return ref

    def locator_hint(value: str) -> str:
        try:
            ip_network(value, strict=False)
        except ValueError:
            if value.startswith("topology:"):
                return "Use an exact current node reference from Workbench or explore, not an edge or stale version."
            return ("Use a device, a uniquely visible 'DEVICE OBJECT_NAME', or an explicit "
                    "'DEVICE OBJECT_TYPE OBJECT_NAME' (for example, 'DEVICE interface Vlanif100').")
        return ("An address or prefix alone does not identify a topology object. "
                "A missing route is a statement about a scoped routing table, not a link to a prefix. "
                "Keep it as an observation or unresolved finding if it cannot be represented here.")

    try:
        left = locate(item.subject)
    except (ValueError, ContractViolation):
        return _failure("AMBIGUOUS_SUBJECT", "STRUCTURAL_SUBJECT_UNRESOLVED", "subject",
                        locator_hint(item.subject))
    if component in _INTERFACE_PART_FIELDS and (
        left.object_type != ObjectType.INTERFACE
        or interface_owner is not None and _owner(left) != interface_owner
    ):
        return _failure("AMBIGUOUS_SUBJECT", "STRUCTURAL_INTERFACE_OWNER_REQUIRED", "subject")
    route_parts = component == "ROUTE_PARTS" and item.relation in _NEXT_HOP_LABELS
    right = None
    if item.kind == "relation":
        try:
            assert item.target is not None
            right = locate(item.target)
        except (ValueError, ContractViolation):
            # A reported next-hop address has no ownership dependency. Only
            # an explicit address placeholder can be omitted here; never
            # bypass an invalid device, unknown node, or stale version.
            if not route_parts or not isinstance(hop := (item.attributes or {}).get("next_hop"), str) or (
                item.target not in {hop, f"unknown {hop}"}
            ):
                return _failure("AMBIGUOUS_SUBJECT", "STRUCTURAL_SUBJECT_UNRESOLVED", "target",
                                locator_hint(item.target))

    def unavailable_source(field: str, ref: str) -> dict[str, JsonValue]:
        hint = (
            "This is an observation lookup reference, not the evidence for this item. "
            "Use the matching window's evidence_ref/source_ref, or use look to restore the relevant range."
            if ref.startswith("obs:") else
            "Use a current, delivered normalized fact or an evidence_ref/source_ref for the supporting "
            "stdout window. If it is not visible, use look to retrieve it before citing."
        )
        return _failure("SOURCE_NOT_AUTHORIZED", "STRUCTURAL_SOURCE_UNAVAILABLE", field, hint)

    for index, ref in enumerate(item.basis_refs):
        field = f"basis_refs[{index}]"
        if ref.startswith(("receipt:", "span:")) and access is not None:
            try:
                selected = access.scoping_assertion_windows((ref,), material_cache)
            except (ContractViolation, PermissionDenied, UnsupportedCapability) as exc:
                if str(exc).partition(":")[0] in _HARD_SOURCE_ERRORS:
                    raise
                return unavailable_source(field, ref)
            if not selected or any(
                roots.get(row.observation_id) != row or not current(row) for row, *_ in selected
            ):
                return unavailable_source(field, ref)
            windows[ref] = selected
            snapshots[ref] = tuple(sorted({row.observation_id for row, *_ in selected}))
            continue
        record = active.get(ref)
        if ref not in delivered_evidence or record is None or record.fact.get("kind") == "raw_cli":
            return unavailable_source(field, ref)
        sources = tuple(sorted(source_observation_ids((record,))))
        if (
            not record.fact or not sources or not all(current(roots.get(root)) for root in sources)
            or (record.version.config_epoch, record.version.state_epoch) != (
                before_epochs.config_epoch, before_epochs.state_epoch,
            )
        ):
            return unavailable_source(field, ref)
        raw_digest = record.fact.get("stdout_digest") or record.fact.get("archive_digest")
        if raw_digest is not None and (
            access is None or not isinstance(raw_digest, str)
            or not access.permits_topology_window(record.observation_id, raw_digest)
            or record.fact.get("archive_digest") is not None and not access.projection_is_current(record)
        ):
            return unavailable_source(field, ref)
        snapshots[ref] = sources

    def local_basis(ref: TopologyObjectRef) -> tuple[str, ...]:
        device = _owner(ref)
        return tuple(key for key, ids in snapshots.items() if any(roots[i].device.upper() == device for i in ids))

    vrrp_sources: dict[str, set[str]] = {}
    new_vrrp: dict[str, tuple[set[str], tuple[str, ...]]] = {}

    def explicit(ref: TopologyObjectRef, key: str, *, existence: bool) -> bool:
        if ref.object_type == ObjectType.VRRP_INSTANCE and key in vrrp_sources.get(graph.node_id(ref), ()):
            return True
        if key in active:
            fact = active[key].fact
            if fact.get("object") == ref.model_dump(mode="json"):
                return True
            if ref.object_type == ObjectType.DEVICE:
                return key in local_basis(ref)
        return any(
            (not existence or _owner(ref) == row.device.upper()) and (
                ref.object_type == ObjectType.DEVICE and row.device.upper() == _owner(ref)
                or any(_mentions(ref, line, existence=existence) for line in _source_lines(window))
            )
            for window in windows.get(key, ()) for row, *_ in (window,)
        )

    def anchor(ref: str):
        if record := active.get(ref):
            return record.version
        if ref in snapshots and len(snapshots[ref]) == 1:
            return material_anchor(roots[snapshots[ref][0]])
        if (where := source_locator(ref)) is not None and where[0] in roots:
            return material_anchor(roots[where[0]])
        if access is not None and ref.startswith("receipt:"):
            if (receipt := access.confirmed_stdout_receipt(ref)) is not None:
                if receipt.observation_id in roots:
                    return material_anchor(roots[receipt.observation_id])
        return None

    used: set[str] = set()

    def source(refs: Collection[str], validation: TopologyValidation | None = None) -> TopologySource:
        used.update(refs)
        return TopologySource(origin=RelationOrigin.AGENT_PROPOSED, refs=tuple(sorted(set(refs))),
                              producer=producer, validation=validation)

    def covered(obs: str, digest: str, lo: int, hi: int) -> set[str]:
        cursor, refs = lo, set()
        for start, end, ref in sorted(
            (start, end, ref) for ref, rows in windows.items() for row, raw, start, end, _ in rows
            if row.observation_id == obs and raw.digest == digest and start < hi and lo < end
        ):
            if start <= cursor < end:
                cursor = end
                refs.add(ref)
                if cursor >= hi:
                    return refs
        return set()

    def qualified_parser(
        source_: TopologySource, *, consume: bool = True, matched: set[str] | None = None,
    ) -> bool:
        if source_.origin != RelationOrigin.OBSERVATION_DERIVED:
            return False
        selected = set()
        for ref in source_.refs:
            if ref in snapshots:
                selected.add(ref)
                continue
            if (where := source_locator(ref)) is not None:
                ranges = (where,)
            else:
                # The fixed VRP parser stores exact line offsets on its
                # normalized fact. Do not infer old support from a coincident
                # observation ID or authorize the whole capture by its hash.
                record = active.get(ref)
                observation = roots.get(record.observation_id) if record else None
                fact = vrp_evidence_fact(record, observation, vrp_facts(observation)) if (
                    record and observation and current(observation)
                ) else None
                if fact is None:
                    return False
                digest = record.fact.get("stdout_digest")
                ranges = tuple((observation.observation_id, digest, lo, hi) for lo, hi in fact.ranges)
            for capture, digest, lo, hi in ranges:
                if not (covered_refs := covered(capture, digest, lo, hi)):
                    return False
                selected.update(covered_refs)
        if matched is not None:
            matched.update(selected)
        if consume:
            used.update(selected)
        return True

    def check_sources(tx: "DomainTransaction") -> None:
        if (
            session.case != before_case or session.scope != before_scope or session.epochs != before_epochs
            or session.allow_model_raw_output != before_raw
        ):
            raise ContractViolation("STRUCTURAL_CONTEXT_CHANGED")
        if tx.get(graph.case_id) != before_case:
            raise ContractViolation("STRUCTURAL_CONTEXT_CHANGED")
        cited_evidence = {ref: active[ref] for ref in snapshots if ref in active}
        session.require_current_read_context(tx, tuple(cited_evidence))
        if cited_evidence and {
            row.evidence_id: row for row in tx.evidence(graph.case_id) if row.evidence_id in cited_evidence
        } != cited_evidence:
            raise ContractViolation("STRUCTURAL_SOURCE_CHANGED")
        for ref, ids in snapshots.items():
            if tx.invalidations(graph.case_id, ref) or any(
                tx.observation(graph.case_id, oid) != roots[oid] or not current(roots[oid]) for oid in ids
            ):
                raise ContractViolation("STRUCTURAL_SOURCE_CHANGED")
        if access is not None and windows:
            for ref, selected in windows.items():
                if access.scoping_assertion_windows((ref,), material_cache, recheck_only=True) != selected:
                    raise ContractViolation("STRUCTURAL_SOURCE_CHANGED")

    if route_parts:
        attributes = item.attributes or {}
        prefix, hop = attributes.get("prefix"), attributes.get("next_hop")
        if left.object_type not in {ObjectType.DEVICE, ObjectType.INTERFACE} or (
            not isinstance(prefix, str) or not isinstance(hop, str)
        ):
            return {"status": "NO_VERIFIED_PARTS"}
        try:
            prefix, hop = str(ip_network(prefix, strict=False)), str(ip_address(hop))
        except ValueError:
            return {"status": "NO_VERIFIED_PARTS"}
        refs = []
        parts = []

        def reuse(fact: str, candidates: list[tuple[str, set[str]]], failure: str) -> None:
            ids = {key for key, _ in candidates}
            if len(ids) != 1:
                parts.append({"fact": fact, "outcome": "REJECTED", "code": failure})
                return
            refs.append(next(iter(ids)))
            matched = set().union(*(basis for _, basis in candidates))
            parts.append({"fact": fact, "outcome": "ALREADY_EXISTS",
                          "basis_indices": [i for i, ref in enumerate(item.basis_refs) if ref in matched]})

        reports = []
        egress = attributes.get("egress", attributes.get("out_interface"))
        context = attributes.get("routing_context")
        coherent_egress = True
        if left.object_type == ObjectType.INTERFACE:
            if egress is not None and egress != left.identity.get("name"):
                coherent_egress = False
            egress = left.identity.get("name")
        for ref in visible_refs if coherent_egress else ():
            edge = original.edges.get(ref)
            if edge is None or not isinstance(route := edge.target, RouteNextHopRef) or (
                route.observer != _owner(left) or route.prefix != prefix or route.next_hop != hop
                or egress is not None and route.out_interface != egress
                or context is not None and route.routing_context != context
            ):
                continue
            basis: set[str] = set()
            if any(qualified_parser(src, consume=False, matched=basis) for src in edge.sources):
                reports.append((ref, basis))
        reuse("LOCAL_RIB", reports, "STRUCTURAL_LOCAL_ROUTE_UNSUPPORTED")
        if right is not None and right.object_type == ObjectType.INTERFACE:
            owners = []
            if (node := original.nodes.get(graph.node_id(right))) is not None and node.id in visible_refs:
                points = [("reported_ip_prefix", node.attributes.get("reported_ip_prefix"))]
                addresses = node.attributes.get("ip_addresses")
                if (isinstance(addresses, list) and len(addresses) == 1
                        and len(node.attribute_sources.get("ip_addresses", ())) == 1):
                    points.append(("ip_addresses", addresses[0]))
                # Do not attribute a member of a merged multi-address list
                # to an unrelated source for that list.
                for field, value in points:
                    if ((fields := _address_fields(value)) is None
                            or fields["address"].partition("/")[0] != hop):
                        continue
                    basis = set()
                    if any(qualified_parser(src, consume=False, matched=basis)
                           for src in node.attribute_sources.get(field, ())):
                        owners.append((node.id, basis))
            reuse("REMOTE_ADDRESS", owners, "STRUCTURAL_REMOTE_ADDRESS_BASIS_REQUIRED")
        if not refs:
            return {"status": "NO_VERIFIED_PARTS"}
        with session.store.transaction(write=False) as tx:
            check_sources(tx)
        return {"status": "PARTIAL", "parts": parts, "topology_refs": refs}

    def cited_interface_state(field: str, value: JsonValue) -> bool:
        # A second brief table may have replaced the original attribute source.
        # Only confirm an unchanged value from the exact, independently delivered row.
        if field not in {"physical_state", "protocol_state", "physical_marker", "protocol_marker"}:
            return False
        for oid in {oid for ids in snapshots.values() for oid in ids}:
            row = roots[oid]
            raw = vrp_stdout(row)
            if raw is None or row.device.upper() != _owner(left):
                continue
            for fact in vrp_facts(row).values():
                if (fact.object == left and field in fact.attributes and fact.attributes[field] == value
                        and qualified_parser(archived_cli_source(oid, raw.digest, fact.ranges))):
                    return True
        return False

    def reason() -> bool:
        # A bounded explanation ties the evidence to the open interpretation;
        # it is never checked in place of an actual material anchor.
        return bool(item.reason and len(item.reason.strip()) >= 8)


    segments: tuple[Window, ...] | None = None

    def cited_segments() -> tuple[Window, ...]:
        nonlocal segments
        if segments is None:
            segments = tuple(_citation_segments(
                [window for rows in windows.values() for window in rows],
            ))
        return segments

    def linux_fields(device: str, kind: str) -> Iterator[tuple[str, JsonValue, set[str]]]:
        for row, raw, start, end, data in cited_segments():
            if row.device.upper() != device:
                continue
            for name, key, value, lines in scoped_linux_cli_rows(row, raw, start, end, data):
                if key != kind or name is None:
                    continue
                matches = [
                    covered(row.observation_id, raw.digest, line.start, line.end) for line in lines
                ]
                if matches and all(matches):
                    yield name, value, set().union(*matches)

    def linux_rows(node: TopologyObjectRef, kind: str) -> Iterator[tuple[JsonValue, set[str]]]:
        if node.object_type == ObjectType.INTERFACE:
            for name, value, refs in linux_fields(_owner(node), kind):
                if name == node.identity.get("name"):
                    yield value, refs

    def vrrp_blocks(node: TopologyObjectRef) -> Iterator[
        tuple[ObjectRef, dict[str, JsonValue], set[str], tuple[str, ...]]
    ]:
        for row, raw, start, end, data in cited_segments():
            if row.device.upper() != _owner(node):
                continue
            for identity, fields, ranges in scoped_vrrp_runtime(row, raw, start, end, data):
                interface = node.identity.get("interface", node.identity.get("name"))
                if identity.identity["interface"] != interface:
                    continue
                matches = [covered(row.observation_id, raw.digest, lo, hi) for lo, hi in ranges]
                if matches and all(matches):
                    yield (identity, fields, set().union(*matches),
                           archived_cli_source(row.observation_id, raw.digest, ranges).refs)

    def cited_default_routes(
        node: TopologyObjectRef, *, egress: str | None = None,
    ) -> dict[tuple[str, str | None], set[str]]:
        device = _owner(node)
        interface = node.identity.get("name") if node.object_type == ObjectType.INTERFACE else egress
        routes = defaultdict(set)
        for name, value, refs in linux_fields(device, "reported_route"):
            if (
                isinstance(value, dict) and value.get("prefix") == "0.0.0.0/0"
                and value.get("routing_context") == "main" and (interface is None or name == interface)
            ):
                routes[name, value.get("next_hop")].update(refs)
        # Existing scoped RIB and Linux producers independently bind each row
        # to the exact interface, route context and archived attachment ranges.
        for candidate in original.nodes.values():
            ref = candidate.object
            if (
                ref.object_type != ObjectType.INTERFACE or _owner(ref) != device
                or (interface is not None and ref.identity.get("name") != interface)
            ):
                continue
            name = ref.identity["name"]
            for hint in original.route_observations(candidate.id):
                if (
                    hint.value.prefix != "0.0.0.0/0"
                    or hint.value.routing_context not in {"main", "default"}
                    or hint.value.out_interface != name
                ):
                    continue
                support: set[str] = set()
                for entry in hint.sources:
                    qualified_parser(entry, consume=False, matched=support)
                if support:
                    routes[name, hint.value.next_hop].update(support)
        return routes

    def cited_neighbor_macs(node: TopologyObjectRef, ip: str) -> dict[str, set[str]]:
        neighbors = defaultdict(set)
        for value, refs in linux_rows(node, "reported_neighbor"):
            if isinstance(value, dict) and value.get("ip") == ip and (mac := _mac(value.get("mac"))):
                neighbors[mac].update(refs)
        return neighbors

    def relation_validation(
        label: str, fields: Collection[str], refs: Collection[str],
    ) -> TopologyValidation | None:
        # The check consumes only authenticated slices. If a proof includes
        # normalized facts rather than stdout, keep its real refs without
        # pretending to have independently exercised an archive-window rule.
        if not refs or not all(ref in windows for ref in refs):
            return None
        locators = tuple(sorted({
            locator for ref in refs for row, raw, lo, hi, _ in windows[ref]
            for locator in archived_cli_source(row.observation_id, raw.digest, ((lo, hi),)).refs
        }))
        if len(locators) > 8:
            return None
        return TopologyValidation(rule=f"cli_{label}:v1", fields=tuple(sorted(fields)), locators=locators)

    def relation_parameters(
        facts: dict[str, tuple[JsonValue, set[str]]], aliases: dict[str, str] | None = None,
    ) -> dict[str, tuple[JsonValue, set[str]]] | None:
        parameters = {}
        for raw_key, raw in (item.attributes or {}).items():
            key = (aliases or {}).get(raw_key, raw_key)
            if key not in facts:
                return None
            expected, support = facts[key]
            if key in {"via_vip", "vrid", "virtual_mac", "vrrp_state"}:
                value = _vr_value({"via_vip": "virtual_ip", "vrrp_state": "state"}.get(key, key), raw)
            elif key == "next_hop":
                try:
                    value = str(ip_address(raw)) if isinstance(raw, str) else None
                except ValueError:
                    value = None
            elif key == "next_hop_mac":
                value = _mac(raw)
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

    def resolve_vrrp(ref: TopologyObjectRef, field: str) -> ObjectRef | dict[str, JsonValue]:
        assert isinstance(ref, ObjectRef) and ref.object_type == ObjectType.VRRP_INSTANCE

        identity = dict(ref.identity)
        vip = identity.pop("virtual_ip", None)

        def fits(obj: TopologyObjectRef) -> bool:
            return obj.object_type == ObjectType.VRRP_INSTANCE and all(
                obj.identity.get(key) == value for key, value in identity.items()
            )

        matches: list[tuple[ObjectRef, str, set[str]]] = []
        for node in original.nodes.values():
            if node.id not in visible_refs or not fits(node.object) or not isinstance(node.object, ObjectRef):
                continue
            support: set[str] = set()
            for entry in node.sources:
                qualified_parser(entry, consume=False, matched=support)
            vip_support: set[str] = set()
            if vip is not None:
                current_vip = _vr_value("virtual_ip", node.attributes.get("virtual_ip"))
                if current_vip is not None and current_vip != vip:
                    continue
                if current_vip == vip:
                    for entry in node.attribute_sources.get("virtual_ip", ()):
                        qualified_parser(entry, consume=False, matched=vip_support)
            if not support or vip is not None and not vip_support:
                # A previously constructed node can also be reproven by the
                # exact cited raw block; its Agent provenance is not proof.
                raw_support = set().union(*(
                    refs for observed, fields, refs, _ in vrrp_blocks(node.object)
                    if observed == node.object and (vip is None or fields.get("virtual_ip") == vip)
                ))
                if not raw_support:
                    continue
                support.update(raw_support)
            support.update(vip_support)
            matches.append((node.object, node.id, support))
        if len(matches) > 1:
            qualifiers = []
            for key, label in (("interface", "interface"), ("vrid", "VRID"),
                               ("family", "IP family"), ("vrf", "VRF/routing scope")):
                if len({obj.identity.get(key) for obj, _, _ in matches}) > 1:
                    qualifiers.append(label)
            return _failure(
                "AMBIGUOUS_SUBJECT", "STRUCTURAL_SUBJECT_AMBIGUOUS", field,
                f"Multiple current cited VRRP instances match. Specify {', '.join(qualifiers)} "
                "or use an authorized object reference.",
            )
        if matches:
            obj, node_id, support = matches[0]
            vrrp_sources[node_id] = support
            used.update(support)
            return obj

        # No candidate may fill missing qualifiers. Only a complete, independently
        # proved locator can use the existing graph construction path.
        if {"interface", "vrid", "family"} <= identity.keys():
            complete = canonical_object(ObjectRef(object_type=ObjectType.VRRP_INSTANCE, identity=identity))
            key = graph.node_id(complete)
            if key not in original.nodes:
                for obj, fields, refs, locators in vrrp_blocks(complete):
                    if obj == complete and (vip is None or fields.get("virtual_ip") == vip):
                        new_vrrp[key] = refs, locators
                        vrrp_sources[key] = refs
                        return complete
        return _failure(
            "AMBIGUOUS_SUBJECT", "STRUCTURAL_SUBJECT_UNRESOLVED", field,
            "The supplied VRRP identity does not match a current, cited instance. Check owner, "
            "interface, VRID, IP family and routing scope against the source.",
        )

    if not item.subject.startswith("topology:") and left.object_type == ObjectType.VRRP_INSTANCE:
        resolved = resolve_vrrp(left, "subject")
        if isinstance(resolved, dict):
            return resolved
        left = resolved
    if (
        item.kind == "relation" and item.target and not item.target.startswith("topology:")
        and right is not None and right.object_type == ObjectType.VRRP_INSTANCE
    ):
        resolved = resolve_vrrp(right, "target")
        if isinstance(resolved, dict):
            return resolved
        right = resolved

    relation: NetworkRelationType | None = None
    if item.kind == "relation":
        assert right is not None
        assert item.relation is not None
        label = topology_domain_label(item.relation)
        if graph.node_id(left) == graph.node_id(right) or label in _NON_RELATIONS:
            return _failure("INVALID_RELATION", "STRUCTURAL_RELATION_UNSPECIFIC", "relation")
        relation = NetworkRelationType.__members__.get(label.upper())
        if relation is None and any("reported_device" in ref.identity for ref in (left, right)):
            return _failure("INSUFFICIENT_BASIS", "STRUCTURAL_ENDPOINT_NOT_ESTABLISHED", "target")
        if relation is not None:
            try:
                require_relation_endpoints(relation, left, right)
            except ValueError:
                return _failure("INVALID_RELATION", "STRUCTURAL_RELATION_ENDPOINTS", "relation",
                                ("ROUTE_NEXT_HOP reports a scoped RIB next hop, not a remote interface. "
                                 "Reuse the existing route report; matching addresses do not prove "
                                 "ownership. Cite independent adjacency evidence to establish it.")
                                if relation == NetworkRelationType.ROUTE_NEXT_HOP else None)

    def default_gateway() -> tuple[set[str], dict[str, tuple[JsonValue, set[str]]]] | dict[str, JsonValue]:
        if (
            right is None or left.object_type not in {ObjectType.DEVICE, ObjectType.INTERFACE}
            or right.object_type not in {ObjectType.INTERFACE, ObjectType.VRRP_INSTANCE}
            or _owner(left) == _owner(right)
        ):
            return _failure("INVALID_RELATION", "STRUCTURAL_GATEWAY_ENDPOINTS", "relation",
                            "Use the client device or egress and a distinct VRRP service interface or instance.")
        routes = cited_default_routes(left)
        if len(routes) != 1 or next(iter(routes))[1] is None:
            return _failure("INSUFFICIENT_BASIS", "STRUCTURAL_GATEWAY_DEFAULT_ROUTE_REQUIRED",
                            "basis_refs", "Cite the client's unambiguous default route and its egress.")
        (egress, vip), route_refs = next(iter(routes.items()))
        assert vip is not None
        client_interface = canonical_object(ObjectRef(
            object_type=ObjectType.INTERFACE, identity={"device": _owner(left), "name": egress},
        ))
        neighbors = cited_neighbor_macs(client_interface, vip)
        if len(neighbors) != 1:
            return _failure("INSUFFICIENT_BASIS", "STRUCTURAL_GATEWAY_NEIGHBOR_REQUIRED",
                            "basis_refs", "Cite the client egress neighbor IP-to-MAC for the routed VIP.")
        mac, neighbor_refs = next(iter(neighbors.items()))
        owners: dict[tuple[int, str], set[str]] = {}
        mismatch = False
        for ref, fields, support, _ in vrrp_blocks(right):
            if (
                fields.get("virtual_ip") != vip or ref.identity["family"] != "ipv4"
                or (right.object_type == ObjectType.VRRP_INSTANCE and ref != right)
            ):
                continue
            vrid = int(ref.identity["vrid"])
            state = _vr_value("state", fields.get("state"))
            key = graph.node_id(ref)
            instance = original.nodes.get(key)
            current_match = (
                instance is not None and instance.attributes.get("virtual_ip") == vip
                and _vr_value("state", instance.attributes.get("state")) == state
            )
            if (
                fields.get("virtual_mac") != mac or mac != f"00005e0001{vrid:02x}"
                or not (current_match or right == ref and key in new_vrrp)
            ):
                mismatch = True
            elif isinstance(state, str):
                owners.setdefault((vrid, state), set()).update(support)
        if mismatch or len(owners) != 1:
            return _failure("INSUFFICIENT_BASIS", "STRUCTURAL_GATEWAY_VRRP_REQUIRED", "basis_refs",
                            "Cite positive VRRP output for this target showing the same VIP and MAC.")
        (vrid, state), owner_refs = next(iter(owners.items()))
        if state != "MASTER":
            return _failure("INSUFFICIENT_BASIS", "STRUCTURAL_GATEWAY_VRRP_NOT_MASTER", "basis_refs",
                            "The cited VRRP role does not establish that the target was Master.")
        support = route_refs | neighbor_refs | owner_refs
        params = relation_parameters({
            "via_vip": (vip, support), "vrid": (vrid, owner_refs),
            "virtual_mac": (mac, neighbor_refs | owner_refs), "vrrp_state": (state, owner_refs),
        }, {"virtual_ip": "via_vip", "vip": "via_vip"})
        if params is None:
            allowed = {"via_vip", "virtual_ip", "vip", "vrid", "virtual_mac", "vrrp_state"}
            if not (item.attributes or {}).keys() <= allowed:
                return _failure("INVALID_ARGUMENTS", "STRUCTURAL_GATEWAY_ATTRIBUTE_SHAPE", "attributes",
                                "Use only association VIP, VRID, virtual MAC or role; assert endpoint properties separately.")
            return _failure("INSUFFICIENT_BASIS", "STRUCTURAL_GATEWAY_VALUE_MISMATCH",
                            "attributes", "The gateway field conflicts with the matched observations.")
        return support, params

    def local_default_egress() -> tuple[set[str], dict[str, tuple[JsonValue, set[str]]]] | dict[str, JsonValue]:
        if (
            right is None or left.object_type != ObjectType.DEVICE
            or right.object_type != ObjectType.INTERFACE or _owner(left) != _owner(right)
        ):
            return _failure("INVALID_RELATION", "STRUCTURAL_LOCAL_EGRESS_ENDPOINTS", "relation",
                            "Use the reporting device and its own egress interface; this is not a remote owner.")
        routes = cited_default_routes(left, egress=right.identity["name"])
        if len(routes) != 1:
            return _failure("INSUFFICIENT_BASIS", "STRUCTURAL_LOCAL_EGRESS_ROUTE_REQUIRED", "basis_refs",
                            "Cite the reported default route on this local interface.")
        (_, hop), refs = next(iter(routes.items()))
        neighbors = cited_neighbor_macs(right, hop) if hop is not None else {}
        mac, neighbor_refs = next(iter(neighbors.items())) if len(neighbors) == 1 else (None, set())
        params = relation_parameters({
            "prefix": ("0.0.0.0/0", refs), "next_hop": (hop, refs),
            "next_hop_mac": (mac, neighbor_refs),
        })
        if params is None:
            return _failure("INSUFFICIENT_BASIS", "STRUCTURAL_LOCAL_EGRESS_VALUE_UNPROVED", "attributes",
                            "Use the cited default prefix and next hop; a MAC requires that interface's neighbor mapping.")
        return refs | set().union(*(refs for _, refs in params.values())), params

    def remote_next_hop() -> tuple[set[str], dict[str, tuple[JsonValue, set[str]]]] | dict[str, JsonValue]:
        if (
            right is None or left.object_type != ObjectType.INTERFACE
            or right.object_type != ObjectType.INTERFACE or _owner(left) == _owner(right)
        ):
            return _failure("INVALID_RELATION", "STRUCTURAL_NEXT_HOP_ENDPOINTS", "relation",
                            "Use local egress and the actual remote interface, not a guessed device or address.")
        default = cited_default_routes(left)
        if len(default) != 1 or next(iter(default))[1] is None:
            return _failure("INSUFFICIENT_BASIS", "STRUCTURAL_NEXT_HOP_ROUTE_REQUIRED", "basis_refs",
                            "Cite a default route with a unique next-hop address on the local egress.")
        (_, hop), route_refs = next(iter(default.items()))
        node = original.nodes.get(graph.node_id(right))
        ownership: set[str] = set()
        if node is not None:
            for key in ("reported_ip_prefix", "ip_addresses"):
                raw = node.attributes.get(key)
                values = raw if isinstance(raw, list) else [raw]
                for value in values:
                    # A named routing context is not proved reachable by a
                    # default-context route; a VRRP VIP is not an interface address.
                    prefix = value.get("address") if isinstance(value, dict) else value
                    if (
                        not isinstance(prefix, str) or prefix.partition("/")[0] != hop
                        or (isinstance(value, dict) and "routing_context" in value)
                    ):
                        continue
                    for entry in node.attribute_sources.get(key, ()):
                        qualified_parser(entry, consume=False, matched=ownership)
        if not ownership:
            return _failure("INSUFFICIENT_BASIS", "STRUCTURAL_NEXT_HOP_OWNER_REQUIRED", "basis_refs",
                            "Cite evidence that the routed address is reported by the distinct remote interface.")
        assert hop is not None and node is not None
        neighbors = cited_neighbor_macs(left, hop)
        remote_mac = _mac(node.attributes.get("mac_address"))
        mac_refs: set[str] = set()
        if remote_mac is not None and set(neighbors) == {remote_mac}:
            for entry in node.attribute_sources.get("mac_address", ()):
                qualified_parser(entry, consume=False, matched=mac_refs)
        if remote_mac is None or not mac_refs:
            return _failure("INSUFFICIENT_BASIS", "STRUCTURAL_NEXT_HOP_BINDING_REQUIRED", "basis_refs",
                            "Cite the local neighbor mapping and the matching remote interface MAC.")
        support = route_refs | ownership | mac_refs | neighbors[remote_mac]
        params = relation_parameters({"next_hop": (hop, support), "next_hop_mac": (remote_mac, support)})
        if params is None:
            return _failure("INSUFFICIENT_BASIS", "STRUCTURAL_NEXT_HOP_VALUE_UNPROVED", "attributes",
                            "Use the observed next-hop IP; do not use this relation to assign other properties.")
        return support, params

    def vr_instance() -> tuple[TopologyNode, dict[str, tuple[JsonValue, TopologySource]]] | dict[str, JsonValue]:
        if left.object_type not in {ObjectType.INTERFACE, ObjectType.VRRP_INSTANCE}:
            return _failure("AMBIGUOUS_SUBJECT", "STRUCTURAL_VRRP_WRONG_OWNER", "subject",
                            "VRRP state belongs to an authorized VRRP instance, not a device or address.")
        expected: dict[str, JsonValue] = {}
        for key, raw in (item.attributes or {}).items():
            if (field := _VRRP_ALIASES.get(key)) is None:
                if key in _KNOWN_ATTRIBUTES or key in _NETWORK_VALUE_FIELDS:
                    return _failure("INVALID_ARGUMENTS", "STRUCTURAL_VRRP_MIXED_OWNERS", f"attributes.{key}",
                                    "Separate the interface property from the VRRP instance.")
                return _failure("UNSUPPORTED_REPRESENTATION", "STRUCTURAL_VRRP_UNMAPPED",
                                "attributes", "Share the unmapped observation with its source in the handoff or report.")
            val = _vr_value(field, raw)
            if val is None or (field in expected and expected[field] != val):
                return _failure("INVALID_ARGUMENTS", "STRUCTURAL_VRRP_INVALID_VALUE", "attributes",
                                "Use a valid VRID, family, IP, MAC, role, or priority for that field.")
            expected[field] = val
        family = expected.get("family")
        if isinstance(address := expected.get("virtual_ip"), str):
            from_vip = f"ipv{ip_address(address).version}"
            if family is not None and family != from_vip:
                return _failure("AMBIGUOUS_SUBJECT", "STRUCTURAL_VRRP_FAMILY_MISMATCH", "attributes",
                                "The supplied family and VIP disagree; use the cited instance identity.")
            family = from_vip
        vrid = expected.get("vrid")
        if left.object_type == ObjectType.VRRP_INSTANCE:
            if vrid not in {None, int(left.identity["vrid"])} or family not in {None, left.identity["family"]}:
                return _failure("AMBIGUOUS_SUBJECT", "STRUCTURAL_VRRP_IDENTITY_MISMATCH", "subject",
                                "Use the VRRP interface, VRID and family from current cited material.")
            vrid, family = int(left.identity["vrid"]), left.identity["family"]
        interface = left.identity.get("interface", left.identity.get("name"))
        available = [
            node for node in original.nodes.values()
            if node.id in visible_refs and node.object.object_type == ObjectType.VRRP_INSTANCE
            and _owner(node.object) == _owner(left) and node.object.identity.get("interface") == interface
            and (left.object_type != ObjectType.VRRP_INSTANCE or node.object == left)
            and any(qualified_parser(entry, consume=False)
                    for name in ("virtual_ip", "state") for entry in node.attribute_sources.get(name, ()))
        ]
        if not available:
            return _failure("INSUFFICIENT_BASIS", "STRUCTURAL_VRRP_SOURCE_REQUIRED", "basis_refs",
                            "Cite positive VRRP instance output for this interface; a RIB is not VRRP evidence.")
        matches = [node for node in available if vrid in {None, int(node.object.identity["vrid"])}
                   and family in {None, node.object.identity["family"]}]
        if len(matches) != 1:
            return _failure("AMBIGUOUS_SUBJECT", "STRUCTURAL_VRRP_IDENTITY_MISMATCH", "subject",
                            "Select the uniquely evidenced VRRP instance by interface, VRID and IP family.")
        [node] = matches
        updates: dict[str, tuple[JsonValue, TopologySource]] = {}
        for field, value in expected.items():
            if field in {"family", "vrid"}:
                continue
            old = _vr_value(field, node.attributes.get(field))
            if old == value and any(qualified_parser(entry) for entry in node.attribute_sources.get(field, ())):
                continue
            if field in {"master_ip", "virtual_mac"}:
                # Extra canonical fields are accepted only from a complete live
                # block for this exact instance, never from the Agent's reason.
                rows = [(fields[field], refs, locators)
                        for ident, fields, refs, locators in vrrp_blocks(node.object)
                        if ident == node.object and field in fields]
                if rows and all(found == value for found, _, _ in rows) and old in {None, value}:
                    refs = set().union(*(refs for _, refs, _ in rows))
                    if old == value:
                        used.update(refs)
                        continue
                    normalized = (
                        ":".join(value[i:i + 2] for i in range(0, 12, 2))
                        if field == "virtual_mac" and isinstance(value, str) else value
                    )
                    updates[field] = (normalized, source(refs, TopologyValidation(
                        rule="cli_vrrp_runtime_record:v1", fields=(field,), locators=rows[0][2],
                    )))
                    continue
                if rows:
                    old = rows[0][0]
            if old is None or old == value:
                return _failure("INSUFFICIENT_BASIS", "STRUCTURAL_VRRP_FIELD_UNCOVERED", "basis_refs",
                                "Cite the exact field of the current VRRP instance, not only its interface or VIP.")
            return _failure("INSUFFICIENT_BASIS", "STRUCTURAL_VRRP_VALUE_MISMATCH", "attributes",
                            "The proposed VRRP value does not match the current instance.")
        if not used:
            for field in ("virtual_ip", "state"):
                if any(qualified_parser(entry) for entry in node.attribute_sources.get(field, ())):
                    break
        return node, updates

    def ensure(ref: TopologyObjectRef, *, existence_asserted: bool = False) -> TopologyNode | None:
        key = graph.node_id(ref)
        node = graph.nodes.get(key)
        if node is not None and (key in vrrp_sources or key in visible_refs and not existence_asserted):
            return node
        if node is not None and key in visible_refs and any(qualified_parser(entry) for entry in node.sources):
            return node
        if key in new_vrrp:
            refs, locators = new_vrrp[key]
            return graph.put_node(ref, source(refs, TopologyValidation(
                rule="cli_vrrp_runtime_record:v1", fields=("interface", "vrid", "family"), locators=locators,
            )))
        own = tuple(ref_ for ref_ in local_basis(ref) if explicit(ref, ref_, existence=True))
        if not own:
            return None
        if isinstance(ref, OpenTopologyObject) and not reason():
            return None
        return graph.put_node(ref, source(own))

    entity = None
    verified_relation: tuple[set[str], dict[str, tuple[JsonValue, set[str]]]] | None = None
    vrrp_owner = None
    vrrp_updates: dict[str, tuple[JsonValue, TopologySource]] = {}
    vr_keys = (item.attributes or {}).keys()
    is_vrrp = item.kind != "relation" and bool(vr_keys) and (
        left.object_type == ObjectType.VRRP_INSTANCE or bool(vr_keys & _VRRP_SIGNAL)
    )
    if is_vrrp:
        verified = vr_instance()
        if isinstance(verified, dict):
            return verified
        vrrp_owner, vrrp_updates = verified
        left = vrrp_owner.object
    route_checks: list[tuple[RouteObservation, tuple[str, ...], tuple[str, ...]]] = []

    def link_issue() -> dict[str, JsonValue] | None:
        assert right is not None
        if not reason():
            return _failure("INSUFFICIENT_BASIS", "STRUCTURAL_RELATION_LINK_REQUIRED", "reason",
                            "Explain how the cited observations connect the subject and target.")
        missing = [field for field, obj in (("subject", left), ("target", right))
                   if not any(explicit(obj, ref, existence=False) for ref in snapshots)]
        if not missing:
            return None
        sides = " and ".join(missing)
        detail = f"The cited material does not identify the {sides}. Cite delivered evidence for that endpoint."
        if label == "default_route_next_hop":
            detail += (" A local route establishes a reported next-hop address, not remote ownership. "
                       "Use explore to reuse the route report; keep the remote owner unresolved unless supported.")
        return _failure("INSUFFICIENT_BASIS", "STRUCTURAL_RELATION_LINK_REQUIRED", "basis_refs", detail)

    if item.kind == "relation":
        assert right is not None
        lnode, rnode = ensure(left), ensure(right)
        if lnode is None or rnode is None:
            return _failure("INSUFFICIENT_BASIS", "STRUCTURAL_ENDPOINT_NOT_ESTABLISHED",
                            "subject" if lnode is None else "target",
                            "Use an existing visible object or cite evidence that establishes this endpoint. "
                            "A separate failed assertion cannot establish it for this item.")
        if not local_basis(left) and not local_basis(right):
            return _failure("INSUFFICIENT_BASIS", "STRUCTURAL_RELATION_SOURCE_SCOPE", "basis_refs")
        if relation is None:
            if label == "default_gateway_via":
                if (
                    left.object_type == ObjectType.DEVICE and right.object_type == ObjectType.INTERFACE
                    and _owner(left) == _owner(right)
                ):
                    label = "default_route_egress"
                elif _owner(left) != _owner(right) and (
                    right.object_type == ObjectType.VRRP_INSTANCE or (
                        right.object_type == ObjectType.INTERFACE and (
                            bool({"via_vip", "vip", "virtual_ip", "virtual_mac", "vrid", "vrrp_state"}
                                 & (item.attributes or {}).keys())
                            or next(vrrp_blocks(right), None) is not None
                        )
                    )
                ):
                    label = "default_gateway_is"
                else:
                    return _failure(
                        "INVALID_RELATION", "STRUCTURAL_GATEWAY_MEANING_AMBIGUOUS", "relation",
                        "Specify a local default egress, a cited VRRP gateway service, or a sourced remote next hop.",
                    )
            if label in {"default_gateway_is", "default_route_egress", "next_hop_is"}:
                if label == "default_gateway_is":
                    checked = default_gateway()
                elif label == "default_route_egress":
                    checked = local_default_egress()
                else:
                    checked = remote_next_hop()
                if isinstance(checked, dict):
                    return checked
                verified_relation = checked
                if not reason():
                    return _failure("INSUFFICIENT_BASIS", "STRUCTURAL_RELATION_LINK_REQUIRED", "reason",
                                    "Explain what ties these endpoints together in the cited material.")
            elif (issue := link_issue()) is not None:
                return issue
            try:
                scope = left.scope if isinstance(left, OpenTopologyObject) else {}
                right_scope = right.scope if isinstance(right, OpenTopologyObject) else {}
                if any(scope[k] != right_scope[k] for k in scope.keys() & right_scope.keys()):
                    return _failure("AMBIGUOUS_SUBJECT", "STRUCTURAL_RELATION_SCOPE_CONFLICT", "target")
                entity = graph.put_edge(
                    "OPEN", lnode.id, rnode.id, (
                        source(verified_relation[0], relation_validation(
                            label, ("association", *verified_relation[1]), verified_relation[0],
                        )) if verified_relation else source(snapshots)
                    ),
                    open_semantics=OpenTopologyRelation(label=label, scope={**scope, **right_scope}),
                )
            except (ContractViolation, ValueError):
                return _failure("INVALID_RELATION", "STRUCTURAL_RELATION_INVALID", "relation")
        else:
            existing = graph.edges.get(graph.edge_id(relation, lnode.id, rnode.id))
            if relation != NetworkRelationType.REPORTED_CONNECTIVITY:
                if existing is None or not any(qualified_parser(entry) for entry in existing.sources):
                    return _failure("INSUFFICIENT_BASIS", "STRUCTURAL_RULE_NO_MATCH", "basis_refs")
                entity = existing
            elif (issue := link_issue()) is not None:
                return issue
            else:
                entity = graph.put_edge(relation, lnode.id, rnode.id, source(snapshots))
    else:
        # A verified route can independently establish its own real egress;
        # validate the exact route before touching graph, even on duplicate.
        for key, value in (item.attributes or {}).items():
            if _route_label(key) is None:
                continue
            if route_checks:
                return _failure("INVALID_ARGUMENTS", "STRUCTURAL_ROUTE_ALIAS_CONFLICT", "attributes")
            try:
                route = _route(left, value)
            except (ValueError, ValidationError):
                return _failure("UNSUPPORTED_REPRESENTATION", "STRUCTURAL_ROUTE_SHAPE", "attributes")
            if access is None:
                return _failure("SOURCE_NOT_AUTHORIZED", "STRUCTURAL_SOURCE_UNAVAILABLE", "basis_refs")
            try:
                locators = access.scoping_route_support(tuple(windows), route, _owner(left), material_cache)
            except PermissionDenied:
                return _failure("SOURCE_NOT_AUTHORIZED", "STRUCTURAL_SOURCE_UNAVAILABLE", "basis_refs")
            except (ContractViolation, UnsupportedCapability) as exc:
                if str(exc).partition(":")[0] in _HARD_SOURCE_ERRORS:
                    raise
                return _failure("INSUFFICIENT_BASIS", "STRUCTURAL_RULE_NO_MATCH", "basis_refs")
            if not locators:
                return _failure("INSUFFICIENT_BASIS", "STRUCTURAL_RULE_NO_MATCH", "basis_refs")
            support = tuple(
                ref for ref, rows in windows.items() if any(
                    (where := source_locator(locator)) is not None
                    and row.observation_id == where[0] and raw.digest == where[1]
                    and start < where[3] and where[2] < end
                    for row, raw, start, end, _ in rows for locator in locators
                )
            )
            if not support:
                raise ContractViolation("STRUCTURAL_SOURCE_CHANGED")
            route_checks.append((route, locators, support))
        entity = vrrp_owner or ensure(left, existence_asserted=item.kind == "object" and not route_checks)
        if entity is None and route_checks:
            route, locations, supports = route_checks[0]
            entity = graph.put_node(left, source(supports, TopologyValidation(
                rule=SCOPED_ROUTE_RULE, fields=("out_interface",), locators=locations,
            )))
        if entity is None:
            return _failure("INSUFFICIENT_BASIS", "STRUCTURAL_SUBJECT_NOT_ESTABLISHED", "basis_refs")


    def complete_address_capture(entry: TopologySource) -> bool:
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

    def check_network_field(key: str, value: JsonValue) -> dict[str, JsonValue] | None:
        assert entity is not None
        if left.object_type != ObjectType.INTERFACE or item.kind == "relation":
            return _failure("AMBIGUOUS_SUBJECT", "STRUCTURAL_INTERFACE_OWNER_REQUIRED", "subject",
                            f"{key} belongs to a particular interface, not a device or relation. "
                            "Use explore to locate the evidenced interface on its owning device; "
                            "cite that interface's address/route rows, not a remote role.")
        if not local_basis(left):
            return _failure("INSUFFICIENT_BASIS", "STRUCTURAL_ATTRIBUTE_OWNER_BASIS", "basis_refs",
                            "Cite an observation from the device that owns this interface.")
        if key in {"ip_address", "ip_addresses"}:
            if key == "ip_addresses" and isinstance(value, list):
                collection, proposed = True, value
            else:
                collection, proposed = False, [value]
            parsed = [_address_fields(item) for item in proposed]
            if not parsed or any(address is None for address in parsed):
                return _failure("INVALID_ARGUMENTS", "STRUCTURAL_IP_ADDRESS_FORMAT", "attributes",
                                "Use an address with its prefix length, or a list of such addresses.")
            members = [address for address in parsed if address is not None]
            if len({a["address"] for a in members}) != len(members):
                return _failure("INVALID_ARGUMENTS", "STRUCTURAL_IP_ADDRESS_DUPLICATE", "attributes",
                                "List each interface address no more than once.")
            # VRP's unscoped summary reports one address/prefix, not a collection.
            # Do not relabel that fact in the graph or use it to prove absence of siblings.
            known = entity.attributes.get("ip_addresses")
            prefix = entity.attributes.get("reported_ip_prefix")
            has_prefix = _address_fields(prefix) is not None
            known_properties: dict[str, list[JsonValue]] = {}
            if isinstance(known, list):
                known_properties["ip_addresses"] = known
            if not collection and has_prefix:
                known_properties["reported_ip_prefix"] = [prefix]
            if not known_properties:
                return _failure("INSUFFICIENT_BASIS", "STRUCTURAL_IP_ADDRESS_SOURCE_REQUIRED", "basis_refs",
                                ("ip_addresses asserts the complete interface set. An interface brief "
                                 "can establish a member, not completeness. Query the existing interface "
                                 "or use ip_address for a single evidenced prefix. A RIB or VRRP role "
                                 "alone is not interface address evidence." if collection else
                                 "ip_address asserts one interface member. Cite that interface's "
                                 "address report; a RIB or VRRP role alone is insufficient."))
            matching = [
                field for field, values in known_properties.items()
                if all(any(_matches_address(want, have) for have in values) for want in members)
                and (not collection or len(values) == len(members) and (
                    not has_prefix or any(_matches_address(want, prefix) for want in members)
                ))
            ]
            if not matching:
                return _failure("INSUFFICIENT_BASIS", "STRUCTURAL_IP_ADDRESS_VALUE_MISMATCH", f"attributes.{key}",
                                ("ip_addresses asserts all addresses, including other families, not "
                                 "append. The proposed set does not match. Query the existing interface "
                                 "or use ip_address for a single evidenced member." if collection else
                                 "The proposed ip_address member does not match this interface. "
                                 "Check its family, prefix length and cited row."))
            if any((not collection or complete_address_capture(entry)) and qualified_parser(entry)
                   for field in matching for entry in entity.attribute_sources.get(field, ())):
                return None
            if not collection and "ip_addresses" in matching:
                [wanted] = members
                for values, refs in linux_rows(left, "ip_addresses"):
                    if isinstance(values, list) and any(_matches_address(wanted, row) for row in values):
                        used.update(refs)
                        return None
            return _failure("INSUFFICIENT_BASIS", "STRUCTURAL_IP_ADDRESS_FIELD_UNCOVERED", "basis_refs",
                            ("ip_addresses requires a supported complete all-family address capture "
                             "and coverage of its rows. Even the whole brief cannot prove completeness. "
                             "Query the interface or cite a reported prefix as one ip_address member."
                             if collection else "ip_address needs the interface heading and matching "
                             "address row in the cited material; another interface's row is insufficient."))
        if key == "mac_address":
            wanted = _mac(value)
            if wanted is not None and wanted == _mac(entity.attributes.get("mac_address")):
                if any(qualified_parser(entry) for entry in entity.attribute_sources.get(key, ())):
                    return None
            return _failure("INSUFFICIENT_BASIS", "STRUCTURAL_INTERFACE_MAC_UNSUPPORTED", "basis_refs",
                            "Cite the MAC reported for this interface, not an observed neighbor's MAC.")
        if key in {"default_gateway", "connected_subnet"}:
            try:
                if not isinstance(value, str):
                    raise ValueError("address required")
                wanted = str(ip_address(value)) if key == "default_gateway" else str(ip_network(value))
            except ValueError:
                return _failure("INVALID_ARGUMENTS", "STRUCTURAL_LOCAL_ROUTE_FORMAT", "attributes",
                                "Use a gateway IP or the full directly connected prefix.")
            for fact, refs in linux_rows(left, "reported_route"):
                if not isinstance(fact, dict) or fact.get("routing_context") != "main":
                    continue
                if key == "default_gateway":
                    matches = fact.get("prefix") == "0.0.0.0/0" and fact.get("next_hop") == wanted
                else:
                    matches = fact.get("prefix") == wanted and not fact.get("next_hop") and wanted != "0.0.0.0/0"
                if matches and any(
                    record.value.model_dump(exclude_none=True) == fact
                    for record in original.route_observations(entity.id)
                ):
                    used.update(refs)
                    return None
            return _failure("INSUFFICIENT_BASIS", "STRUCTURAL_LOCAL_ROUTE_UNSUPPORTED", "basis_refs",
                            "Cite the exact reported route through this egress; interface addressing is not a route.")
        return _failure("INSUFFICIENT_BASIS", "STRUCTURAL_INTERFACE_OPER_STATE_UNPROVED", "attributes",
                        "An interface's UP flag can be administrative; cite its reported operational state.")

    assertions: dict[str, tuple[JsonValue, TopologySource]] = dict(vrrp_updates)
    if verified_relation:
        assertions.update({
            f"open:{key}": (value, source(refs, relation_validation(label, (key,), refs)))
            for key, (value, refs) in verified_relation[1].items()
        })
    known_attributes_verified = int(is_vrrp)
    assurance = "DETERMINISTIC" if route_checks or item.kind == "relation" and relation not in (
        None, NetworkRelationType.REPORTED_CONNECTIVITY,
    ) else "GROUNDED_INTERPRETATION"
    properties = dict(item.attributes or {})
    if left.object_type == ObjectType.INTERFACE and item.kind != "relation":
        for alias, field in (("phy", "physical_state"), ("physical", "physical_state"), ("protocol", "protocol_state")):
            if alias in properties:
                if field in properties:
                    return _failure("INVALID_ARGUMENTS", "STRUCTURAL_ATTRIBUTE_DUPLICATE", f"attributes.{field}",
                                    "Use a single value for this interface property.")
                properties[field] = properties.pop(alias)
        for state in ("physical", "protocol"):
            field, marker = f"{state}_state", f"{state}_marker"
            if state == "protocol" and properties.get(marker) == "STP instance discarding":
                properties[marker] = "sd"
            if isinstance(token := properties.get(field), str) and (parts := interface_state(token.lower())) and parts[1]:
                properties[field] = parts[0]
                if properties.setdefault(marker, parts[1]) != parts[1]:
                    return _failure("INSUFFICIENT_BASIS", "STRUCTURAL_ATTRIBUTE_VALUE_MISMATCH",
                                    f"attributes.{marker}", "The supplied state and marker disagree.")
    for key, value in properties.items():
        if is_vrrp or verified_relation:
            continue  # The relevant proposition already checked every supplied field.
        lowered = key.casefold()
        if relation is None and item.kind == "relation" and lowered in _VRRP_ALIASES:
            return _failure("INVALID_ARGUMENTS", "STRUCTURAL_RELATION_ATTRIBUTE_SCOPE", "attributes",
                            "Submit endpoint properties on the endpoint, or specify a sourced association parameter.")
        if lowered in _NETWORK_VALUE_FIELDS:
            if failure := check_network_field(lowered, value):
                return failure
            known_attributes_verified += 1
            continue
        if left.object_type == ObjectType.DEVICE and (
            (lowered == "vrrp_configured" and value is False)
            or (lowered == "pure_l2" and value is True)
            or (lowered == "l3_interfaces" and (
                value in (None, [], False) or isinstance(value, str)
                and value.casefold().startswith(("none", "no ", "empty"))
            ))
        ):
            return _failure("INSUFFICIENT_BASIS", "STRUCTURAL_DEVICE_NEGATIVE_COVERAGE", "attributes",
                            "A local CLI response cannot establish device-wide configuration or ownership absence.")
        if left.object_type == ObjectType.DEVICE and lowered == "vrrp_note":
            report = re.fullmatch(
                r"""(?:display vrrp verbose\s+(?:reports?|reported|returned|says?)\s*:?\s*)?['"]?(VRRP[46] is not configured\.)['"]?""",
                value, re.I,
            ) if isinstance(value, str) else None
            reports = {
                ref: line for ref, rows in windows.items() for window in rows
                if window[0].device.upper() == _owner(left) and window[0].request is not None
                and window[0].request.args.get("command") == "display vrrp verbose"
                for line in _source_lines(window)
                if report is not None and line.casefold() == report[1].casefold()
            }
            if not reports:
                return _failure("INSUFFICIENT_BASIS", "STRUCTURAL_DEVICE_REPORT_UNSUPPORTED", "basis_refs",
                                "Preserve only the bounded VRRP4 command report that was actually cited.")
            assertions["open:vrrp_note"] = (next(iter(reports.values())), source(reports))
            continue
        if _route_label(key) is not None:
            if item.kind == "relation":
                return _failure("UNSUPPORTED_REPRESENTATION", "STRUCTURAL_ROUTE_SHAPE", "attributes")
            continue
        if lowered in _RESERVED_ATTRIBUTES or ":" in key:
            return _failure("INVALID_ARGUMENTS", "STRUCTURAL_ATTRIBUTE_RESERVED", "attributes")
        if isinstance(value, dict) and "prefix" in value and (
            {"next_hop", "out_interface", "interface"} & value.keys()
        ):
            return _failure("UNSUPPORTED_REPRESENTATION", "STRUCTURAL_ROUTE_REQUIRES_CANONICAL_KEY", "attributes")
        if lowered in _KNOWN_ATTRIBUTES:
            field = lowered
            known_value = entity.attributes.get(field)
            if (
                lowered == "admin_state" and left.object_type == ObjectType.INTERFACE
                and item.kind != "relation" and lowered not in entity.attributes
                and entity.attributes.get("physical_state") == "down"
                and entity.attributes.get("physical_marker") == "administratively_down"
            ):
                field, known_value = "physical_marker", "down"
            compare = (lambda data: data.casefold() if isinstance(data, str) else data) if lowered in {
                "admin_state", "physical_state", "protocol_state",
            } else (lambda data: data)
            if field not in entity.attributes:
                return _failure("INSUFFICIENT_BASIS", "STRUCTURAL_ATTRIBUTE_NOT_ESTABLISHED", "attributes",
                                "This property is not proven for this subject; inspect its current parser facts.")
            if compare(known_value) != compare(value):
                return _failure("INSUFFICIENT_BASIS", "STRUCTURAL_ATTRIBUTE_VALUE_MISMATCH", f"attributes.{key}",
                                "The proposed value differs from the current sourced property.")
            if not any(qualified_parser(entry) for entry in entity.attribute_sources.get(field, ())) and not (
                item.kind == "attribute" and left.object_type == ObjectType.INTERFACE
                and cited_interface_state(field, known_value)
            ):
                return _failure("INSUFFICIENT_BASIS", "STRUCTURAL_ATTRIBUTE_FIELD_UNCOVERED", "basis_refs",
                                f"The supplied source does not cover {field}. Use the existing observation without resubmitting it.")
            known_attributes_verified += 1
            continue  # Existing direct parser support is already authoritative.
        # Do not write a second, unscoped account of a report or binding as
        # a device flag. Unknown semantics remain expressible with provenance.
        if (lowered == "has_default_route" or lowered.startswith("has_route_to_")
                or lowered in {"default_route_proto", "default_route_protocol"}
                or re.fullmatch(r"default_route_next_hops?(?:_alt|_[0-9]+)?", lowered)):
            return _failure("UNSUPPORTED_REPRESENTATION", "STRUCTURAL_ROUTE_REQUIRES_CANONICAL_KEY",
                            "attributes", "Query the existing ROUTE_NEXT_HOP reports for the device "
                            "and routing context. A local route is not a separate device attribute. "
                            "Absence from a partial view does not prove no route.")
        if lowered in {"gateway_role", "gateway_owner", "gateway_is_vrrp_vip"}:
            return _failure("UNSUPPORTED_REPRESENTATION", "STRUCTURAL_GATEWAY_RELATION_REQUIRED",
                            "attributes", "A local default route reports a next hop, not its remote "
                            "owner or role. Query the existing report and cite local and remote "
                            "material for a gateway relation rather than an owner attribute.")
        endpoints = (left, right) if right is not None else (left,)
        compatible = tuple(ref for ref in snapshots if any(
            ref in local_basis(endpoint) and explicit(endpoint, ref, existence=False)
            for endpoint in endpoints
        ))
        if any(ref not in compatible and any(roots[obs].device.upper() != _owner(left)
                                              for obs in ids) for ref, ids in snapshots.items()):
            return _failure("INSUFFICIENT_BASIS", "STRUCTURAL_OPEN_REMOTE_SUBJECT_REQUIRED", "basis_refs",
                            "This interpretation cites a different device without a grounded endpoint. "
                            "Use a relation with the evidenced endpoints and both sources, or submit "
                            "only a locally evidenced property. A remote owner has not been established.")
        if not compatible or not reason():
            return _failure("INSUFFICIENT_BASIS", "STRUCTURAL_ATTRIBUTE_LINK_REQUIRED", "basis_refs")
        assurance = "GROUNDED_INTERPRETATION"
        assertions[f"open:{key}"] = (value, source(compatible))
    if is_vrrp or known_attributes_verified and item.kind == "attribute" and not assertions:
        assurance = "DETERMINISTIC"
    if assertions:
        attrs, bases, _ = update_attributes(entity, assertions, anchor)
        entity = entity.model_copy(update={"attributes": attrs, "attribute_sources": bases})
        (graph.nodes if isinstance(entity, TopologyNode) else graph.edges)[entity.id] = entity
    for route, locators, support in route_checks:
        validation = TopologyValidation(
            rule=SCOPED_ROUTE_RULE, fields=tuple(route.model_dump(exclude_none=True)), locators=locators,
        )
        graph.put_route_observation(entity.id, SourcedRouteObservation(
            value=route, sources=(source(support, validation),),
        ))

    changed = [
        ref for previous, after in ((original.nodes, graph.nodes), (original.edges, graph.edges))
        for ref, row in after.items() if previous.get(ref) != row
    ]
    structure = bool(set(graph.nodes) - set(original.nodes) or set(graph.edges) - set(original.edges))
    attr_change = any(
        semantic_attributes(after[ref]) != (semantic_attributes(previous[ref]) if ref in previous else {})
        for previous, after in ((original.nodes, graph.nodes), (original.edges, graph.edges))
        for ref in changed if ref in after
    )
    references = list(dict.fromkeys((entity.id, *changed)))
    receipt: dict[str, JsonValue] = {
        "status": "COMMITTED" if changed else "NO_CHANGE", "topology_refs": references,
        "changed_refs": changed, "assurance": assurance,
        **({"basis_indices": [i for i, ref in enumerate(item.basis_refs) if ref in used]} if used else {}),
    }

    def check(tx: "DomainTransaction") -> None:
        check_sources(tx)
        if access is not None and windows:
            for route, locations, _ in route_checks:
                if access.scoping_route_support(
                    tuple(windows), route, _owner(left), material_cache, recheck_only=True,
                ) != locations:
                    raise ContractViolation("STRUCTURAL_SOURCE_CHANGED")

    if not changed:
        with session.store.transaction(write=False) as tx:
            check(tx)
        return receipt
    changes = [name for name, present in (
        ("STRUCTURE", structure), ("ATTRIBUTES", attr_change), ("SOURCE", True),
    ) if present]
    receipt["changes"] = changes
    graph = type(graph).model_validate(graph.model_dump())
    scope = advance_footprint(tuple(
        roots[ref] for ref in sorted({root for ids in snapshots.values() for root in ids})
    )) if advance_footprint is not None else before_scope
    successor = before_case.advance(CaseStatus.RUNNING)

    def persist(tx: "DomainTransaction") -> None:
        check(tx)
        tx.replace(successor, before_case.revision)
        tx.replace_topology(original, graph)
        if scope != before_scope:
            tx.replace_scope(scope, before_scope.revision)

    session.trace.append("scoping_structural_assertion_committed", {
        "invocation": invocation, "tool_call_id": tool_call_id, "delegation_id": delegation_id,
        "index": item_index, "case_revision": successor.revision, "status": "COMMITTED",
        **({"component": component} if component is not None else {}),
        "topology_refs": changed, "changes": changes, "assurance": assurance,
    }, commit=persist)
    session.case, session.network_context, session.scope = successor, graph, scope
    return receipt
