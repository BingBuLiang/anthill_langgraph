"""Stage sourced Agent proposals; never promote them to parser facts.

The Host resolves/authorizes source references and supplies their actual roots.
The draft is private until the caller commits a successful item. No protocol
proof, rule evaluation, or field-level assertion decomposition is performed.
"""
from collections.abc import Callable, Collection
from ipaddress import ip_address, ip_network
import re

from pydantic import JsonValue
from anthill.network.object_ref import ObjectRef
from anthill.network.read_types import ObjectType
from anthill.contracts.errors import ContractViolation
from anthill.evidence.observation_records import ObservationRecord
from anthill.topology.relations import (
    NetworkRelationType, OpenTopologyObject, OpenTopologyRelation, RelationOrigin,
    TopologyNode, TopologyObjectRef, TopologyProducer,
    RELATION_SPECS, TopologySource, require_relation_endpoints, topology_domain_label,
)
from anthill.topology.updates import StructuralAssertion
from anthill.evidence.citations import Window, source_lines
from anthill.evidence.records import EvidenceRecord
from anthill.network.cli_topology import source_locator
from anthill.network.structural_fields import vrrp_identity
from anthill.network.vrp_topology import scoped_vrrp_runtime, vrp_evidence_fact, vrp_facts, vrp_stdout
from anthill.topology.pool import TopologyPool, canonical_object, semantic_attributes, update_attributes
from anthill.network.objects import IncompleteObjectIdentity
from anthill.topology.query import material_anchor, object_within_devices

# Control metadata cannot be submitted as domain attributes.
_RESERVED_ATTRIBUTES = frozenset("""
    id ref device reporter reported_device owner kind type object object_type identity name local_id
    source target source_id target_id origin refs basis_refs scope status version verified validation
    confidence producer sources attribute_sources authority authorization permissions acl
    reaches_target reachability path connectivity neighbor adjacency interface vrf family
""".split())
_NON_RELATIONS = {"related", "related_to", "association", "connection", "linked", "open"}


def _failure(status: str, code: str, field: str, detail: str | None = None) -> dict[str, JsonValue]:
    return {"status": status, "code": code, "field_path": field,
            **({"detail": detail} if detail is not None else {})}


def _owner(ref: TopologyObjectRef) -> str:
    return ref.identity.get("device", ref.identity.get("reporter", "")).upper()


def _token(text: str, value: str) -> bool:
    return bool(value and re.search(
        rf"(?<![A-Za-z0-9_./:-]){re.escape(value)}(?![A-Za-z0-9_./:-])", text, re.I,
    ))


def _locator(subject: str) -> TopologyObjectRef:
    """Resolve explicit network names only. Never infer an owner from a substring."""
    if match := re.fullmatch(r"([A-Za-z0-9_.-]+):([^:\s]+)(?::VRID(\d+))?", subject, re.I):
        device, interface, vrid = match.groups()
        if vrid is not None:
            return _vrrp_locator(interface, {"device": device, "vrid": vrid})
        return canonical_object(ObjectRef(object_type=ObjectType.INTERFACE,
                                          identity={"device": device, "name": interface}))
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
    values = vrrp_identity(name, identity)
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


def locate_assertion_subjects(
    original: TopologyPool, item: StructuralAssertion, *, visible_refs: Collection[str],
    known: Collection[str], devices: frozenset[str], can_read: Callable[[str], bool],
    bind_visible_version: Callable[[str], str] | None,
) -> tuple[TopologyObjectRef, TopologyObjectRef | None] | dict[str, JsonValue]:
    """Reject invalid subjects before requesting or charging for any source material."""
    def real_device(device: str) -> bool:
        try:
            ip_address(device)
        except ValueError:
            return (device in known and device in devices and can_read(device)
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
                return "Use an exact current node reference from a topology query, not an edge or stale version."
            return ("Start with the actual readable device name, without a DEVICE prefix. "
                    "For interfaces append the word interface and the observed interface name. "
                    "For a VRRP instance also append vrrp, the observed group number and address family, separated by spaces. "
                    "A short local name must identify a unique visible object.")
        return ("An address or prefix alone does not identify a topology object. "
                "A missing route is a statement about a scoped routing table, not a link to a prefix. "
                "Keep it as an observation or unresolved finding if it cannot be represented here.")

    try:
        left = locate(item.subject)
    except (ValueError, ContractViolation):
        return _failure("AMBIGUOUS_SUBJECT", "STRUCTURAL_SUBJECT_UNRESOLVED", "subject",
                        locator_hint(item.subject))
    right = None
    if item.kind == "relation":
        try:
            assert item.target is not None
            right = locate(item.target)
        except (ValueError, ContractViolation):
            return _failure("AMBIGUOUS_SUBJECT", "STRUCTURAL_TARGET_UNRESOLVED", "target",
                            locator_hint(item.target))
    return left, right


def stage_structural_assertion(
    original: TopologyPool, graph: TopologyPool, item: StructuralAssertion, *,
    left: TopologyObjectRef, right: TopologyObjectRef | None,
    producer: TopologyProducer, visible_refs: Collection[str],
    roots: dict[str, ObservationRecord], active: dict[str, EvidenceRecord],
    snapshots: dict[str, tuple[str, ...]], windows: dict[str, tuple[Window, ...]],
    current: Callable[[ObservationRecord | None], bool],
) -> dict[str, JsonValue]:
    """Apply an item to a private draft using already-authorized source roots.

    Agent properties are namespaced separately from parser-owned attributes.
    Canonical route/identity-binding edges remain the deterministic producers'
    responsibility. Typed bindings need exact positive material. New Agent
    writes retain AGENT_PROPOSED provenance.
    """
    if original.case_id != graph.case_id:
        raise ContractViolation("TOPOLOGY_CASE_MISMATCH")
    if item.kind == "relation" and right is None:
        return _failure("UNSUPPORTED_REPRESENTATION", "STRUCTURAL_EXPLICIT_ENDPOINT_REQUIRED", "target")
    endpoints = (left,) if right is None else (left, right)
    owners = {_owner(ref) for ref in endpoints}
    refs = tuple(item.basis_refs)
    # Snapshots are populated by Host after reference delivery and authorization.
    # Reject missing, cross-case, stale, or unrelated roots; do not guess refs.
    for ref in refs:
        ids = snapshots.get(ref, ())
        if not ids or any(
            (root := roots.get(oid)) is None or root.case_id != graph.case_id
            or not current(root) or root.device.upper() not in owners
            for oid in ids
        ):
            return _failure("SOURCE_NOT_AUTHORIZED", "STRUCTURAL_SOURCE_UNAVAILABLE", "basis_refs")
        if ref in active and (
            active[ref].case_id != graph.case_id or active[ref].observation_id not in ids
        ):
            return _failure("SOURCE_NOT_AUTHORIZED", "STRUCTURAL_SOURCE_UNAVAILABLE", "basis_refs")

    def local_basis(obj: TopologyObjectRef) -> tuple[str, ...]:
        return tuple(ref for ref in refs if all(
            roots[oid].device.upper() == _owner(obj) for oid in snapshots[ref]
        ))

    # Match against cited positive protocol output, not against the proposed
    # attributes or a substring in an unrelated observation.
    vrrp: dict[str, set[str]] = {}

    def resolve_vrrp(obj: TopologyObjectRef, field: str) -> TopologyObjectRef | dict[str, JsonValue]:
        if obj.object_type != ObjectType.VRRP_INSTANCE:
            return canonical_object(obj)
        qualifiers = dict(obj.identity)
        vip = qualifiers.pop("virtual_ip", None)
        matches: dict[str, ObjectRef] = {}

        def add(observed: ObjectRef, value: JsonValue, ref: str) -> None:
            if (all(observed.identity.get(k) == v for k, v in qualifiers.items())
                    and (vip is None or vip == value)):
                exact = canonical_object(observed)
                matches[graph.node_id(exact)] = exact
                vrrp.setdefault(graph.node_id(exact), set()).add(ref)

        for ref in local_basis(obj):
            for row, raw, start, end, data in windows.get(ref, ()):
                for observed, values, _ in scoped_vrrp_runtime(row, raw, start, end, data):
                    add(observed, values.get("virtual_ip"), ref)
                # Exact parser ranges can fit inside a smaller cited window
                # without an entire verbose block. Do not parse outside it.
                if vrp_stdout(row) == raw:
                    for fact in vrp_facts(row).values():
                        if (fact.binding == "vrrp_interface" and all(start <= a < b <= end for a, b in fact.ranges)):
                            add(fact.object, fact.attributes.get("virtual_ip"), ref)
            if (record := active.get(ref)) is not None:
                row = roots[record.observation_id]
                fact = vrp_evidence_fact(record, row, vrp_facts(row))
                if fact is not None and fact.binding == "vrrp_interface":
                    add(fact.object, fact.attributes.get("virtual_ip"), ref)
        if len(matches) == 1:
            return next(iter(matches.values()))
        if not matches and {"interface", "vrid", "family"} <= qualifiers.keys() and vip is None:
            exact = canonical_object(obj)
            if graph.node_id(exact) in visible_refs:
                return exact  # Existence only; no binding is proved.
        return _failure(
            "AMBIGUOUS_SUBJECT", "STRUCTURAL_VRRP_AMBIGUOUS" if matches else "STRUCTURAL_VRRP_SOURCE_REQUIRED",
            field, "Use a unique current VRRP instance: DEVICE interface NAME vrrp VRID ipv4|ipv6 "
            "[vip ADDRESS] [vrf NAME]. Cite positive VRRP output for that device and instance.",
        )

    located = []
    for field, obj in zip(("subject", "target"), endpoints):
        try:
            candidate = resolve_vrrp(obj, field)
        except (ValueError, ContractViolation):
            return _failure("AMBIGUOUS_SUBJECT", "STRUCTURAL_SUBJECT_UNRESOLVED", field)
        if isinstance(candidate, dict):
            return candidate
        located.append(candidate)
    left, *rest = located
    right = rest[0] if rest else None
    endpoints = tuple(located)
    label = item.relation
    kind = NetworkRelationType.__members__.get(label.upper()) if label else None
    if kind in {NetworkRelationType.REFERENCE_BINDING, NetworkRelationType.ROUTE_NEXT_HOP}:
        return _failure("UNSUPPORTED_REPRESENTATION", "STRUCTURAL_USE_OBSERVED_RELATION", "relation",
                        "Use an existing observation-derived relation for identity binding or a scoped RIB route.")
    if kind is not None:
        assert right is not None
        try:
            if not isinstance(left, ObjectRef) or not isinstance(right, ObjectRef):
                raise ValueError("typed relation requires canonical endpoints")
            require_relation_endpoints(kind, left, right)
        except ValueError:
            return _failure("INVALID_RELATION", "STRUCTURAL_RELATION_ENDPOINTS", "relation",
                            f"Use {kind.value.lower()}: {RELATION_SPECS[kind].endpoint_signature()} "
                            "(subject to target).")
        if kind is NetworkRelationType.VRRP_INSTANCE_ON_INTERFACE and (
            _owner(left) != _owner(right) or left.identity["interface"] != right.identity["name"]
        ):
            return _failure("INVALID_RELATION", "STRUCTURAL_VRRP_INTERFACE_MISMATCH", "target",
                            "The interface must be on the same device and named in the VRRP instance.")

    def cited(source_ref: str) -> bool:
        if source_ref in refs:
            return True
        locator = source_locator(source_ref)
        return locator is not None and any(
            (row.observation_id, raw.digest) == locator[:2] and lo <= locator[2] < locator[3] <= hi
            for ref in refs for row, raw, lo, hi, _ in windows.get(ref, ())
        )

    def mentions(obj: TopologyObjectRef, ref: str) -> bool:
        if ref in vrrp.get(graph.node_id(obj), ()):
            return True
        if ref in active and active[ref].fact.get("object") == obj.model_dump(mode="json"):
            return True
        return any(
            window[0].observation_id in snapshots[ref]
            and window[0].device.upper() == _owner(obj)
            and (obj.object_type == ObjectType.DEVICE or any(
                _mentions(obj, line, existence=True) for line in source_lines(window)
            ))
            for window in windows.get(ref, ())
        ) or (obj.object_type == ObjectType.DEVICE and ref in local_basis(obj))

    def source(basis: Collection[str]) -> TopologySource:
        return TopologySource(origin=RelationOrigin.AGENT_PROPOSED,
                              refs=tuple(sorted(set(basis))), producer=producer)

    def anchor(ref: str):
        if record := active.get(ref):
            return record.version
        ids = snapshots.get(ref, ())
        return material_anchor(roots[ids[0]]) if len(ids) == 1 else None

    # A known, visible node may be reused; a new object needs local material
    # identifying it. A name in an Agent message alone does not create a node.
    draft = graph.model_copy(deep=True)

    def ensure(obj: TopologyObjectRef) -> TopologyNode | None:
        key = draft.node_id(obj)
        if key in visible_refs and key in draft.nodes:
            return draft.nodes[key]
        via_vrrp = vrrp.get(graph.node_id(left), ()) if (
            kind is NetworkRelationType.VRRP_INSTANCE_ON_INTERFACE and obj == right
        ) else ()
        basis = tuple(ref for ref in local_basis(obj) if ref in via_vrrp or mentions(obj, ref))
        if not basis:
            return None
        return draft.put_node(obj, source(basis))

    if (item.kind != "object" or isinstance(left, OpenTopologyObject)) and not (item.reason and item.reason.strip()):
        return _failure("INSUFFICIENT_BASIS", "STRUCTURAL_REASON_REQUIRED", "reason")
    if any(key in _RESERVED_ATTRIBUTES or ":" in key for key in (item.attributes or {})):
        return _failure("INVALID_ARGUMENTS", "STRUCTURAL_ATTRIBUTE_RESERVED", "attributes")
    if item.attributes and kind is not None:
        return _failure("UNSUPPORTED_REPRESENTATION", "STRUCTURAL_TYPED_EDGE_ATTRIBUTES", "attributes",
                        "Submit the typed link without attributes. Submit sourced properties separately "
                        "on the object they describe.")
    try:
        if kind is not None:
            assert right is not None
            left_id, right_id = graph.node_id(left), graph.node_id(right)
            existing = graph.edges.get(graph.edge_id(kind, left_id, right_id))
            if existing and any(
                support.origin is RelationOrigin.OBSERVATION_DERIVED and all(map(cited, support.refs))
                for support in existing.sources
            ):
                return {"status": "NO_CHANGE", "topology_refs": [existing.id], "changed_refs": [],
                        "basis_indices": list(range(len(refs)))}
            if kind is not NetworkRelationType.VRRP_INSTANCE_ON_INTERFACE or not vrrp.get(left_id):
                return _failure("UNSUPPORTED_REPRESENTATION", "STRUCTURAL_USE_OPEN_RELATION", "basis_refs",
                                "Cite current material establishing this exact typed relationship, "
                                "not just its endpoints. Use a descriptive open relation for interpretation.")

        lnode = ensure(left)
        if lnode is None:
            return _failure("INSUFFICIENT_BASIS", "STRUCTURAL_SUBJECT_NOT_ESTABLISHED", "subject")
        entity = lnode
        if item.kind == "relation":
            assert right is not None and label is not None
            rnode = ensure(right)
            if rnode is None:
                return _failure("INSUFFICIENT_BASIS", "STRUCTURAL_ENDPOINT_NOT_ESTABLISHED", "target")
            if kind is not None:  # Exact positive VRRP evidence was checked above.
                entity = draft.put_edge(kind, lnode.id, rnode.id, source(vrrp[lnode.id]))
            else:
                if not any(mentions(left, ref) or mentions(right, ref) for ref in refs):
                    return _failure("INSUFFICIENT_BASIS", "STRUCTURAL_RELATION_LINK_REQUIRED", "basis_refs")
                # A local capture may explicitly identify a visible remote endpoint.
                def relation_mentions(obj: TopologyObjectRef, ref: str) -> bool:
                    return mentions(obj, ref) or (
                        draft.node_id(obj) in visible_refs and any(
                            window[0].observation_id in snapshots[ref] and any(
                                _token(line, _owner(obj)) and _mentions(obj, line, existence=False)
                                for line in source_lines(window)
                            ) for window in windows.get(ref, ())
                        )
                    )

                if _owner(left) != _owner(right) and not all(
                    any(relation_mentions(obj, ref) for ref in refs) for obj in endpoints
                ):
                    return _failure("INSUFFICIENT_BASIS", "STRUCTURAL_RELATION_SOURCE_SCOPE", "basis_refs")
                if label in _NON_RELATIONS or lnode.id == rnode.id:
                    return _failure("INVALID_RELATION", "STRUCTURAL_RELATION_UNSPECIFIC", "relation")
                scope = left.scope if isinstance(left, OpenTopologyObject) else {}
                other = right.scope if isinstance(right, OpenTopologyObject) else {}
                if any(scope[key] != other[key] for key in scope.keys() & other.keys()):
                    return _failure("AMBIGUOUS_SUBJECT", "STRUCTURAL_RELATION_SCOPE_CONFLICT", "target")
                entity = draft.put_edge("OPEN", lnode.id, rnode.id, source(refs),
                                        open_semantics=OpenTopologyRelation(label=label, scope={**scope, **other}))
        if item.attributes:
            if left.object_type is ObjectType.INTERFACE and item.kind == "attribute" and (
                item.attributes.keys() & {"ip_address", "ip_addresses", "ipv4_address", "ipv6_address"}
            ):
                def routing_table(oid):
                    row = roots[oid]
                    command = row.payload.get("executed_command")
                    return row.operation == "READ_CLI" and isinstance(command, str) and bool(re.match(
                        r"^(?:display (?:ip|ipv6) routing-table|show (?:ip|ipv6) route|ip (?:-[46] )?route)(?:\s|$)",
                        command.strip().casefold(),
                    ))

                if not any(
                    mentions(left, ref) and any(not routing_table(oid) for oid in snapshots[ref])
                    for ref in local_basis(left)
                ):
                    return _failure("INSUFFICIENT_BASIS", "STRUCTURAL_INTERFACE_ADDRESS_NEEDS_DIRECT_SOURCE", "basis_refs")
            if item.kind != "relation" and not any(mentions(left, ref) for ref in local_basis(left)):
                return _failure("INSUFFICIENT_BASIS", "STRUCTURAL_ATTRIBUTE_OWNER_BASIS", "basis_refs")
            values = {f"open:{key}": (value, source(refs)) for key, value in item.attributes.items()}
            attrs, bases, _ = update_attributes(entity, values, anchor)
            entity = entity.model_copy(update={"attributes": attrs, "attribute_sources": bases})
            (draft.nodes if isinstance(entity, TopologyNode) else draft.edges)[entity.id] = entity
        draft.validate_graph()
    except (ValueError, ContractViolation):
        return _failure("INVALID_RELATION" if item.kind == "relation" else "INVALID_ARGUMENTS",
                        "STRUCTURAL_GRAPH_INVALID", "relation" if item.kind == "relation" else "subject")

    changed = [ref for previous, after in ((original.nodes, draft.nodes), (original.edges, draft.edges))
               for ref, row in after.items() if previous.get(ref) != row]
    structure = bool(set(draft.nodes) - set(original.nodes) or set(draft.edges) - set(original.edges))
    attr_change = any(
        semantic_attributes(after[ref]) != (semantic_attributes(previous[ref]) if ref in previous else {})
        for previous, after in ((original.nodes, draft.nodes), (original.edges, draft.edges))
        for ref in changed if ref in after
    )
    graph.nodes.update(draft.nodes)
    graph.edges.update(draft.edges)
    result: dict[str, JsonValue] = {
        "status": "COMMITTED" if changed else "NO_CHANGE",
        "topology_refs": list(dict.fromkeys((entity.id, *changed))),
        "changed_refs": changed,
        "basis_indices": list(range(len(refs))),
    }
    if changed:
        result["changes"] = [name for name, present in (
            ("STRUCTURE", structure), ("ATTRIBUTES", attr_change), ("SOURCE", True),
        ) if present]
    return result
