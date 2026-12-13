"""Ingest observation-derived structures and bind only corroborated endpoints."""

from collections.abc import Callable, Collection, Sequence
from itertools import product

from anthill.case.records import CaseRecord
from anthill.evidence.records import EvidenceRecord
from anthill.evidence.observation_records import ObservationRecord
from anthill.topology.relations import (
    RelationInput, NetworkRelationType, RelationOrigin, RouteNextHopRef, TopologyNode, TopologySource, UnresolvedRef,
)
from anthill.network.object_ref import ObjectRef
from anthill.network.read_types import ObjectType
from anthill.network.cli_topology import source_locator
from anthill.network.derivation import DerivationGap, relations_from_reported_context
from anthill.topology.pool import MaterialAnchor, ObservedAttributes, TopologyPool, canonical_object
from anthill.topology.query import material_anchor


def initial_topology(
    case: CaseRecord, *, known_devices: Collection[str],
) -> tuple[TopologyPool, tuple[DerivationGap, ...]]:
    """Initialize from reported connections without converting gaps into relations."""
    derived = relations_from_reported_context(
        case_id=case.case_id, reported_context=case.task.reported_context, known_devices=known_devices,
    )
    return TopologyPool(case_id=case.case_id).ingest(derived.relations), derived.gaps


def ingest_observation(
    before: TopologyPool, observation: ObservationRecord, *, relations: Sequence[RelationInput],
    attributes: Sequence[ObservedAttributes], committed: Sequence[ObservationRecord],
    evidence: Callable[[str], EvidenceRecord | None], span_origin: Callable[[str], str | None],
    events: Sequence[dict], devices: Collection[str],
) -> TopologyPool:
    observations = {row.observation_id: row for row in committed}
    delivered = {
        f"receipt:{event['payload']['receipt_id']}": event["payload"]["observation_id"]
        for event in events if event.get("kind") == "evidence_window_delivered"
        and event["payload"].get("substantive")
    } if attributes else {}

    def locate(ref: str):
        if record := evidence(ref):
            return record.version
        if (locator := source_locator(ref)) is not None:
            root = observation if locator[0] == observation.observation_id else observations.get(locator[0])
            return material_anchor(root) if root is not None else None
        origin = delivered.get(ref, ref.removeprefix("observation:"))
        if ref.startswith("span:"):
            origin = span_origin(ref) or ref
        row = observations.get(origin)
        return material_anchor(row) if row else None

    topology = before.ingest(relations, attributes=attributes, locate=locate)
    if topology is not before:
        topology = bind_corroborated_endpoints(topology, frozenset(devices), locate)
    return topology


def _global_arp_macs(node: TopologyNode, ip: str, kind: str) -> set[str]:
    table = node.attributes.get("reported_neighbors")
    return {
        row["mac"] for row in table if isinstance(row, dict)
        and row.get("ip") == ip and row.get("type") == kind
        and row.get("routing_context") == "default" and isinstance(row.get("mac"), str)
    } if isinstance(table, list) else set()


def bind_corroborated_endpoints(
    topology: TopologyPool, known_devices: frozenset[str], locate: MaterialAnchor,
) -> TopologyPool:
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

    updated = topology
    reports = tuple(topology.edges.values())
    links = {}
    for edge in reports:
        reference = edge.target
        if not isinstance(reference, UnresolvedRef) or reference.reported_device not in known_devices:
            continue
        endpoint = topology.node_id(canonical_object(ObjectRef(
            object_type=ObjectType.INTERFACE,
            identity={"device": reference.reported_device, "name": reference.reported_interface},
        )))
        if endpoint == edge.source or (node := topology.nodes.get(endpoint)) is None:
            continue
        for report_source in edge.sources:
            for local_source in node.sources:
                if not compatible(report_source, local_source) or not (
                    set(report_source.refs) - set(local_source.refs)
                    and set(local_source.refs) - set(report_source.refs)
                ):
                    continue
                material = combined(report_source, local_source)
                if updated is topology:
                    updated = topology.model_copy(deep=True)
                updated.put_edge(
                    NetworkRelationType.REFERENCE_BINDING, edge.source, endpoint, material,
                    resolves=edge.id,
                )
                links.setdefault(edge.source, []).append((endpoint, material))
    # IOS neighbor tables omit local router ID, area, context and IP.
    # Join only the same interface's unambiguous configuration and separate
    # local address observation. Every locator remains in the eventual proof.
    ospf = []
    for node in topology.nodes.values():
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
                                if updated is topology:
                                    updated = topology.model_copy(deep=True)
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
            local = topology.nodes.get(topology.node_id(canonical_object(ObjectRef(
                object_type=ObjectType.INTERFACE, identity={"device": reference.observer, "name": name},
            ))))
            if local is not None and isinstance(local_ip := local.attributes.get("ip_address"), str):
                next_macs = _global_arp_macs(local, reference.next_hop, "DYNAMIC")
                own_macs = _global_arp_macs(local, local_ip, "NON_AGING")
                for remote_port, lldp_basis in links.get(local.id, ()):
                    port = topology.nodes[remote_port]
                    if len(own_macs) != 1 or _global_arp_macs(port, local_ip, "DYNAMIC") != own_macs:
                        continue
                    for owner in topology.nodes.values():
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
                                if updated is topology:
                                    updated = topology.model_copy(deep=True)
                                updated.put_edge(
                                    NetworkRelationType.REFERENCE_BINDING, edge.source, owner.id,
                                    combined(*bases), resolves=edge.id,
                                )
        for endpoint, link in links.get(edge.source, ()):
            remote = topology.nodes[endpoint]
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
                    if updated is topology:
                        updated = topology.model_copy(deep=True)
                    updated.put_edge(
                        NetworkRelationType.REFERENCE_BINDING, edge.source, endpoint,
                        combined(source, link, address_source), resolves=edge.id,
                    )
    return updated

