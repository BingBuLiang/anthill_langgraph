"""Canonical nodes and edges for the current Case topology."""

from collections.abc import Callable, Mapping, Sequence
from hashlib import sha256
from itertools import product
from json import dumps
from typing import Self, overload

from pydantic import Field, JsonValue, model_validator

from anthill.contracts.base import StrictModel
from anthill.network.object_ref import ObjectRef
from anthill.network.read_types import ObjectType
from anthill.contracts.errors import ContractViolation
from anthill.evidence.records import VersionAnchor
from anthill.topology.relations import (
    RELATION_SPECS,
    EndpointRef,
    NetworkRelationType,
    OpenTopologyObject,
    OpenTopologyRelation,
    RelationInput,
    RelationOrigin,
    RouteNextHopRef,
    RouteObservation,
    SourcedRouteObservation,
    TopologyEdge,
    TopologyNode,
    TopologyObjectRef,
    TopologyRelationType,
    TopologySource,
    UnresolvedEndpoint,
    UnresolvedRef,
    object_fingerprint,
    require_relation_endpoints,
)
from anthill.network.objects import validate_object

type MaterialAnchor = Callable[[str], VersionAnchor | None]
type ObservedAttributes = tuple[ObjectRef | RelationInput, dict[str, JsonValue], TopologySource]


@overload
def canonical_object(ref: ObjectRef) -> ObjectRef: ...


@overload
def canonical_object(ref: OpenTopologyObject) -> OpenTopologyObject: ...


def canonical_object(ref: TopologyObjectRef) -> TopologyObjectRef:
    """Normalize catalog identity; do not route OPEN through the global object catalog."""
    if isinstance(ref, OpenTopologyObject):
        return OpenTopologyObject.model_validate(ref.model_dump())
    if ref.object_type is ObjectType.INTERFACE and "reported_device" in ref.identity:
        raise ValueError("reported endpoint cannot be stored as an interface object")
    qualifiers = {
        ObjectType.VLAN: ("bridge_domain",),
        ObjectType.VRRP_INSTANCE: ("vrf",),
        ObjectType.BGP_PEER: ("instance",),
    }.get(ref.object_type, ())
    identity = {key: value for key, value in ref.identity.items() if key not in qualifiers}
    validated = validate_object(ObjectRef(object_type=ref.object_type, identity=identity))
    values = {
        key: str(value) for key, value in validated.model_dump(mode="json").items()
        if key in identity and value is not None
    }
    if "device" in values:
        values["device"] = values["device"].upper()
    values.update({key: ref.identity[key].strip() for key in qualifiers if key in ref.identity})
    if any(not value for value in values.values()):
        raise ContractViolation("TOPOLOGY_IDENTITY_BLANK")
    return ObjectRef(object_type=ref.object_type, identity=values)


def topology_id(kind: str, case_id: str, *identity: object) -> str:
    wire = dumps((case_id, identity), sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return f"topology:{kind}:{sha256(wire.encode()).hexdigest()[:32]}"


def _sources(*values: TopologySource) -> tuple[TopologySource, ...]:
    keyed: dict[tuple[str, tuple[str, ...], str], TopologySource] = {}
    for item in values:
        guarantee = item.validation
        key = (
            item.origin.value, tuple(sorted(item.refs)),
            dumps(guarantee.model_dump(mode="json"), sort_keys=True)
            if guarantee is not None else "",
        )
        # The same material/guarantee does not gain another independent source
        # because a later tool call named it again.
        keyed.setdefault(key, item)
    return tuple(keyed[key] for key in sorted(keyed))


def semantic_attributes(entity: TopologyNode | TopologyEdge) -> dict[str, JsonValue]:
    return entity.attributes


def _route_support_key(source: TopologySource) -> tuple[str, ...]:
    if source.validation is not None and source.validation.rule == "cli_route_record:v1":
        return tuple(sorted(source.validation.locators))
    if source.origin is RelationOrigin.OBSERVATION_DERIVED:
        return tuple(sorted(source.refs))
    return (source.origin.value, *sorted(source.refs))


def _route_supports(*values: TopologySource) -> tuple[TopologySource, ...]:
    by_record: dict[tuple[str, ...], TopologySource] = {}
    for value in values:
        by_record.setdefault(_route_support_key(value), value)
    return tuple(by_record.values())


def _edge_identity(
    kind: TopologyRelationType, open_semantics: OpenTopologyRelation | None,
) -> tuple[str, bool]:
    if kind == "OPEN" and open_semantics is not None:
        return open_semantics.semantic_key, True
    if isinstance(kind, NetworkRelationType) and open_semantics is None:
        return kind.value, RELATION_SPECS[kind].directed
    raise ValueError("only OPEN relationships require an open semantics descriptor")


def _check_endpoints(
    kind: TopologyRelationType, source: TopologyObjectRef, target: EndpointRef,
) -> None:
    if kind == "OPEN":
        if isinstance(target, UnresolvedEndpoint):
            raise ValueError("OPEN relationships require established endpoints")
        if object_fingerprint(source) == object_fingerprint(target):
            raise ValueError("a topology edge requires distinct endpoints")
        if any("reporter" in item.identity for item in (source, target)):
            raise ValueError("a report-local endpoint requires its canonical reporting relation")
        return
    if not isinstance(source, ObjectRef) or not isinstance(target, (ObjectRef, UnresolvedEndpoint)):
        raise ValueError("canonical relationships require canonical endpoints")
    require_relation_endpoints(kind, source, target)


def compare_sources(
    existing: Sequence[TopologySource], incoming: TopologySource, locate: MaterialAnchor,
) -> int:
    """Return the direction of a definite chronological update within one scope."""
    old = [locate(ref) for source in existing for ref in source.refs]
    new = [locate(ref) for ref in incoming.refs]
    if not old or any(anchor is None for anchor in (*old, *new)):
        return 0
    anchors = [anchor for anchor in (*old, *new) if anchor is not None]
    scopes = {
        (anchor.config_epoch, anchor.state_epoch, anchor.version_scope) for anchor in anchors
    }
    if len(scopes) != 1 or any(not value for value in next(iter(scopes))[:2]):
        return 0
    old_anchors, new_anchors = anchors[:len(old)], anchors[len(old):]
    if max(item.collection_ended_at or item.observed_at for item in old_anchors) < min(
        item.collection_started_at or item.observed_at for item in new_anchors
    ):
        return 1
    if max(item.collection_ended_at or item.observed_at for item in new_anchors) < min(
        item.collection_started_at or item.observed_at for item in old_anchors
    ):
        return -1
    return 0


def update_attributes(
    entity: TopologyNode | TopologyEdge, values: Mapping[str, tuple[JsonValue, TopologySource]],
    locate: MaterialAnchor,
) -> tuple[dict[str, JsonValue], dict[str, tuple[TopologySource, ...]], tuple[str, ...]]:
    attributes = dict(entity.attributes)
    bases = dict(entity.attribute_sources)
    conflicts = []
    for name, (value, source) in values.items():
        old_sources = bases.get(name, ())
        if not old_sources:
            attributes[name], bases[name] = value, (source,)
        elif name in attributes and attributes[name] == value:
            newest = compare_sources(old_sources, source, locate)
            if newest == 1:
                bases[name] = (source,)
            elif newest == 0:
                bases[name] = _sources(*old_sources, source)
        else:
            newest = compare_sources(old_sources, source, locate)
            if newest == 1:
                attributes[name], bases[name] = value, (source,)
            elif newest == 0:
                attributes.pop(name, None)
                bases[name] = _sources(*old_sources, source)
                conflicts.append(name)
    return attributes, bases, tuple(conflicts)


def _global_arp_macs(node: TopologyNode, ip: str, kind: str) -> set[str]:
    table = node.attributes.get("reported_neighbors")
    return {
        row["mac"] for row in table if isinstance(row, dict)
        and row.get("ip") == ip and row.get("type") == kind
        and row.get("routing_context") == "default" and isinstance(row.get("mac"), str)
    } if isinstance(table, list) else set()


class TopologyPool(StrictModel):
    """The Case's current structure, keyed by stable canonical identities."""

    case_id: str = Field(min_length=1)
    nodes: dict[str, TopologyNode] = Field(default_factory=dict)
    edges: dict[str, TopologyEdge] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_graph(self) -> Self:
        for key, node in self.nodes.items():
            if (
                key != node.id or canonical_object(node.object) != node.object
                or self.node_id(node.object) != key
            ):
                raise ValueError("topology node identity mismatch")
        for key, edge in self.edges.items():
            if key != edge.id or any(ref not in self.nodes for ref in edge.node_refs):
                raise ValueError("topology edge identity or endpoint mismatch")
            source, target = self.endpoints(edge)
            _check_endpoints(edge.relation_type, source, target)
            self._check_binding(edge.relation_type, edge.source, edge.resolves)
            if edge.open_semantics is not None and (
                OpenTopologyRelation.model_validate(edge.open_semantics.model_dump())
                != edge.open_semantics
            ):
                raise ValueError("noncanonical open relationship")
            if self.edge_id(
                edge.relation_type, edge.source, edge.target, open_semantics=edge.open_semantics,
                resolves=edge.resolves,
            ) != key:
                raise ValueError("topology edge key mismatch")
        for entity in (*self.nodes.values(), *self.edges.values()):
            if (
                not entity.sources
                or not entity.attributes.keys() <= entity.attribute_sources.keys()
                or any(not name.strip() or not sources
                       for name, sources in entity.attribute_sources.items())
            ):
                raise ValueError("topology attributes require source references")
        return self

    def fingerprints(self) -> dict[str, str]:
        """Compare current entities across a pass without retaining previous graph data."""
        return {
            row.id: sha256(dumps(
                row.model_dump(mode="json"), sort_keys=True, separators=(",", ":"),
            ).encode()).hexdigest()
            for row in (*self.nodes.values(), *self.edges.values())
        }

    def changed_attributes(self, previous: Self) -> dict[str, list[str]]:
        changes = {}
        for table, old_table in ((self.nodes, previous.nodes), (self.edges, previous.edges)):
            for ref, entity in table.items():
                old = old_table.get(ref)
                fields = set(entity.attribute_sources) | entity.attributes.keys()
                if old is not None:
                    fields.update(old.attribute_sources.keys() | old.attributes.keys())
                    fields = {
                        name for name in fields
                        if entity.attribute_sources.get(name) != old.attribute_sources.get(name)
                        or entity.attributes.get(name) != old.attributes.get(name)
                        or (name in entity.attributes) != (name in old.attributes)
                    }
                if fields:
                    changes[ref] = sorted(fields)
        return changes

    def semantic_key(self, ref: str) -> tuple:
        """Order known graph objects without depending on Case-bound identities."""
        if ref in self.nodes:
            return "", object_fingerprint(self.nodes[ref].object)
        edge = self.edges[ref]
        endpoints = tuple(map(object_fingerprint, self.endpoints(edge)))
        if not edge.directed:
            endpoints = tuple(sorted(endpoints))
        return edge.semantic_relation, *endpoints

    def node_id(self, ref: TopologyObjectRef) -> str:
        return topology_id("node", self.case_id, object_fingerprint(ref))

    def edge_id(
        self, kind: TopologyRelationType, source: str, target: str | UnresolvedEndpoint, *,
        open_semantics: OpenTopologyRelation | None = None, resolves: str | None = None,
    ) -> str:
        meaning, directed = _edge_identity(kind, open_semantics)
        if isinstance(target, UnresolvedEndpoint):
            if not directed:
                raise ValueError("unresolved targets require a directed report")
            return topology_id("edge", self.case_id, meaning, source, object_fingerprint(target))
        endpoints = (source, target) if directed else sorted((source, target))
        key = (*endpoints, resolves) if resolves else endpoints
        return topology_id("edge", self.case_id, meaning, *key)

    def _check_binding(self, kind: TopologyRelationType, source: str, resolves: str | None) -> None:
        if kind is not NetworkRelationType.REFERENCE_BINDING:
            if resolves is not None:
                raise ValueError("only a binding can resolve a reported relation")
            return
        report = self.edges.get(resolves or "")
        if report is None or not isinstance(report.target, UnresolvedEndpoint) or report.source != source:
            raise ValueError("binding must refer to its original scoped report")

    def endpoints(self, edge: TopologyEdge) -> tuple[TopologyObjectRef, EndpointRef]:
        target = self.nodes[edge.target].object if isinstance(edge.target, str) else edge.target
        return self.nodes[edge.source].object, target

    def put_node(
        self, ref: TopologyObjectRef, material: TopologySource,
    ) -> TopologyNode:
        ref = canonical_object(ref)
        identity = self.node_id(ref)
        node = self.nodes.get(identity)
        sources = _sources(*node.sources, material) if node else (material,)
        updated = (
            node.model_copy(update={"sources": sources}) if node
            else TopologyNode(id=identity, object=ref, sources=sources)
        )
        self.nodes[identity] = updated
        return updated

    def put_edge(
        self, kind: TopologyRelationType, source: str, target: str | UnresolvedEndpoint,
        material: TopologySource, *, open_semantics: OpenTopologyRelation | None = None,
        resolves: str | None = None,
    ) -> TopologyEdge:
        if source not in self.nodes or (isinstance(target, str) and target not in self.nodes):
            raise ContractViolation("TOPOLOGY_ENDPOINT_UNAVAILABLE")
        endpoint = self.nodes[target].object if isinstance(target, str) else target
        _check_endpoints(kind, self.nodes[source].object, endpoint)
        self._check_binding(kind, source, resolves)
        _, directed = _edge_identity(kind, open_semantics)
        if not directed:
            assert isinstance(target, str)
            source, target = sorted((source, target))
        identity = self.edge_id(kind, source, target, open_semantics=open_semantics, resolves=resolves)
        edge = self.edges.get(identity)
        merge = _route_supports if isinstance(target, RouteNextHopRef) else _sources
        sources = merge(*edge.sources, material) if edge else (material,)
        updated = (
            edge.model_copy(update={"sources": sources}) if edge
            else TopologyEdge(
                id=identity, source=source, target=target, relation_type=kind,
                open_semantics=open_semantics, sources=sources, resolves=resolves,
            )
        )
        self.edges[identity] = updated
        return updated

    def put_route_observation(
        self, node_id: str, item: SourcedRouteObservation,
    ) -> TopologyEdge:
        """Commit scoped reported route sources to the canonical relation set."""
        node = self.nodes[node_id]
        target = RouteNextHopRef.model_validate({
            **item.value.model_dump(), "kind": "RIB_NEXT_HOP",
            "observer": node.object.identity["device"],
        })
        for material in item.sources:
            edge = self.put_edge(NetworkRelationType.ROUTE_NEXT_HOP, node_id, target, material)
        return edge

    def route_observations(self, node_id: str) -> tuple[SourcedRouteObservation, ...]:
        """Read reported route values and sources, without fabricating a FIB view."""
        return tuple(
            SourcedRouteObservation(
                value=RouteObservation.model_validate(edge.target.model_dump(exclude={
                    "kind", "observer",
                })), sources=edge.sources,
            )
            for edge in self.edges.values()
            if edge.source == node_id and isinstance(edge.target, RouteNextHopRef)
        )

    def bind_corroborated_endpoints(
        self, known_devices: frozenset[str], locate: MaterialAnchor,
    ) -> Self:
        """Bind only exact, current-scope local reads plus independent report evidence."""
        def compatible(*supports: TopologySource) -> bool:
            anchors = [locate(ref) for support in supports for ref in support.refs]
            epochs = {(anchor.config_epoch, anchor.state_epoch) for anchor in anchors if anchor}
            return (
                bool(anchors) and all(anchor is not None for anchor in anchors)
                and len(epochs) == 1 and all(next(iter(epochs)))
                and all(support.origin is RelationOrigin.OBSERVATION_DERIVED for support in supports)
            )

        def combined(*supports: TopologySource) -> TopologySource:
            return TopologySource(
                origin=RelationOrigin.OBSERVATION_DERIVED,
                refs=tuple(dict.fromkeys(ref for support in supports for ref in support.refs)),
            )

        updated = self
        reports = tuple(self.edges.values())
        links = {}
        for edge in reports:
            reference = edge.target
            if not isinstance(reference, UnresolvedRef) or reference.reported_device not in known_devices:
                continue
            endpoint = self.node_id(canonical_object(ObjectRef(
                object_type=ObjectType.INTERFACE,
                identity={"device": reference.reported_device, "name": reference.reported_interface},
            )))
            if endpoint == edge.source or (node := self.nodes.get(endpoint)) is None:
                continue
            for report_source in edge.sources:
                for local_source in node.sources:
                    if not compatible(report_source, local_source) or not (
                        set(report_source.refs) - set(local_source.refs)
                        and set(local_source.refs) - set(report_source.refs)
                    ):
                        continue
                    material = combined(report_source, local_source)
                    if updated is self:
                        updated = self.model_copy(deep=True)
                    updated.put_edge(
                        NetworkRelationType.REFERENCE_BINDING, edge.source, endpoint, material,
                        resolves=edge.id,
                    )
                    links.setdefault(edge.source, []).append((endpoint, material))
        # IOS neighbor tables omit local router ID, area, context and IP.
        # Join only the same interface's unambiguous configuration and separate
        # local address observation. Every locator remains in the eventual proof.
        ospf = []
        for node in self.nodes.values():
            rows = node.attributes.get("ospf_peer_reports")
            if not isinstance(rows, list) or node.object.identity.get("device") not in known_devices:
                continue
            basis = node.attribute_sources.get("ospf_peer_reports", ())
            for item in rows:
                if not isinstance(item, dict):
                    continue
                if "area" in item:
                    ospf.extend((node, item, source) for source in basis)
                    continue
                conf = node.attributes.get("ospf_interface_config")
                if (not isinstance(conf, dict) or conf.get("routing_context") != "default"
                    or node.attributes.get("ip_address") != conf.get("local_ip")):
                    continue
                for peer in basis:
                    for cfg in node.attribute_sources.get("ospf_interface_config", ()):
                        for addr in node.attribute_sources.get("ip_address", ()):
                            if compatible(peer, cfg, addr):
                                ospf.append((node, {**item, **conf}, combined(peer, cfg, addr)))
        by_local, by_wire_endpoint = {}, {}
        for node, peer, basis in ospf:
            by_local.setdefault(node.id, []).append((peer, basis))
            key = tuple(peer.get(field) for field in ("area", "local_ip", "router_id"))
            if all(isinstance(value, str) for value in key):
                by_wire_endpoint.setdefault(key, []).append((node, peer, basis))

        for edge in reports:
            reference = edge.target
            if not isinstance(reference, RouteNextHopRef) or not reference.next_hop:
                continue
            if reference.routing_context.casefold() in {"unknown", "unspecified"}:
                continue
            if reference.routing_context == "default":
                for forward, local_peer in by_local.get(edge.source, ()):
                    key = tuple(forward.get(field) for field in ("area", "peer_ip", "peer_router"))
                    if forward.get("state") != "Full" or key[1] != reference.next_hop:
                        continue
                    for remote, reverse, remote_peer in by_wire_endpoint.get(key, ()):
                        if (
                            remote.object.identity.get("device") == reference.observer
                            or reverse.get("state") != "Full"
                            or reverse.get("peer_ip") != forward.get("local_ip")
                            or reverse.get("peer_router") != forward.get("router_id")
                        ):
                            continue
                        addresses = remote.attributes.get("ip_addresses")
                        if reverse.get("routing_context") == "default":
                            # IOS metadata already includes independently observed local address.
                            addr_bases = (remote_peer,)
                        elif isinstance(addresses, list) and any(
                            isinstance(item, dict)
                            and isinstance(value := item.get("address"), str)
                            and value.partition("/")[0] == reference.next_hop
                            and item.get("routing_context") in {None, "default"}
                            for item in addresses
                        ):
                            addr_bases = remote.attribute_sources.get("ip_addresses", ())
                        else:
                            continue
                        for rib_source in edge.sources:
                            for addr in addr_bases:
                                if compatible(rib_source, local_peer, remote_peer, addr):
                                    if updated is self:
                                        updated = self.model_copy(deep=True)
                                    updated.put_edge(
                                        NetworkRelationType.REFERENCE_BINDING, edge.source, remote.id,
                                        combined(rib_source, local_peer, remote_peer, addr), resolves=edge.id,
                                    )
            # A device-anchored gateway row does not identify its egress or
            # owner. For a global IPv4 RIB require a unique same-RIB connected
            # candidate, a dynamic local ARP reply, a corroborated neighbor
            # port, reciprocal ARP on that port, and the peer's explicit local
            # interface ARP/address. The L3 owner need not be the LLDP port.
            candidate = edge.attributes.get("connected_egress_candidate")
            if (reference.out_interface is None and reference.routing_context == "default"
                and isinstance(candidate, dict) and candidate.get("routing_context") == "default"
                and isinstance(name := candidate.get("interface"), str)):
                local = self.nodes.get(self.node_id(canonical_object(ObjectRef(
                    object_type=ObjectType.INTERFACE, identity={"device": reference.observer, "name": name},
                ))))
                if local is not None and isinstance(local_ip := local.attributes.get("ip_address"), str):
                    next_macs = _global_arp_macs(local, reference.next_hop, "DYNAMIC")
                    own_macs = _global_arp_macs(local, local_ip, "NON_AGING")
                    for remote_port, lldp_basis in links.get(local.id, ()):
                        port = self.nodes[remote_port]
                        if len(own_macs) != 1 or _global_arp_macs(port, local_ip, "DYNAMIC") != own_macs:
                            continue
                        for owner in self.nodes.values():
                            if owner.object.identity.get("device") != port.object.identity.get("device"):
                                continue
                            if len(next_macs) != 1 or _global_arp_macs(owner, reference.next_hop, "INTERFACE") != next_macs:
                                continue
                            values = owner.attributes.get("ip_addresses")
                            if not isinstance(values, list) or not any(
                                isinstance(item, dict) and isinstance(value := item.get("address"), str)
                                and value.partition("/")[0] == reference.next_hop
                                and item.get("routing_context") in {None, "default"} for item in values
                            ):
                                continue
                            for bases in product(
                                edge.sources, edge.attribute_sources.get("connected_egress_candidate", ()),
                                local.attribute_sources.get("reported_neighbors", ()),
                                local.attribute_sources.get("ip_address", ()), (lldp_basis,),
                                port.attribute_sources.get("reported_neighbors", ()),
                                owner.attribute_sources.get("reported_neighbors", ()),
                                owner.attribute_sources.get("ip_addresses", ()),
                            ):
                                if compatible(*bases):
                                    if updated is self:
                                        updated = self.model_copy(deep=True)
                                    updated.put_edge(
                                        NetworkRelationType.REFERENCE_BINDING, edge.source, owner.id,
                                        combined(*bases), resolves=edge.id,
                                    )
            for endpoint, link in links.get(edge.source, ()):
                remote = self.nodes[endpoint]
                values = remote.attributes.get("ip_addresses")
                if not isinstance(values, list) or not any(
                    isinstance(item, dict)
                    and isinstance(address := item.get("address"), str)
                    and address.partition("/")[0] == reference.next_hop
                    and item.get("routing_context") == reference.routing_context
                    for item in values
                ):
                    continue
                for source in edge.sources:
                    for address_source in remote.attribute_sources.get("ip_addresses", ()):
                        if not compatible(source, link, address_source):
                            continue
                        if updated is self:
                            updated = self.model_copy(deep=True)
                        updated.put_edge(
                            NetworkRelationType.REFERENCE_BINDING, edge.source, endpoint,
                            combined(source, link, address_source), resolves=edge.id,
                        )
        return updated

    def ingest(
        self, relations: Sequence[RelationInput], *,
        attributes: Sequence[ObservedAttributes] = (), locate: MaterialAnchor | None = None,
    ) -> Self:
        if not (relations or attributes):
            return self
        updated = self.model_copy(deep=True)
        reports = tuple(
            item for item, _, _ in attributes
            if isinstance(item, RelationInput) and isinstance(item.target_object, UnresolvedEndpoint)
        )
        for relation in (*relations, *reports):
            if self.case_id != relation.case_id:
                raise ContractViolation("TOPOLOGY_CASE_MISMATCH")
            updated.put_edge(
                relation.relation_type,
                updated.put_node(relation.source_object, relation.material).id,
                (relation.target_object if isinstance(relation.target_object, UnresolvedEndpoint)
                 else updated.put_node(relation.target_object, relation.material).id),
                relation.material,
            )
        for target, values, source in attributes:
            if isinstance(target, RelationInput):
                left = updated.node_id(canonical_object(target.source_object))
                right = (
                    target.target_object if isinstance(target.target_object, UnresolvedEndpoint)
                    else updated.node_id(canonical_object(target.target_object))
                )
                entity = updated.edges[updated.edge_id(target.relation_type, left, right)]
            else:
                entity = updated.put_node(target, source)
            if values:
                if locate is None:
                    raise ContractViolation("TOPOLOGY_MATERIAL_ANCHOR_REQUIRED")
                ordinary = {name: (value, source) for name, value in values.items()}
                merged, bases, _ = update_attributes(entity, ordinary, locate)
                replacement = {"attributes": merged, "attribute_sources": bases}
                if isinstance(entity, TopologyNode):
                    updated.nodes[entity.id] = entity.model_copy(update=replacement)
                else:
                    updated.edges[entity.id] = entity.model_copy(update=replacement)
        return updated
