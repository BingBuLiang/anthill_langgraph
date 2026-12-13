"""Validate committed structural knowledge at use time."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from ipaddress import ip_address, ip_interface
from itertools import islice
from typing import TYPE_CHECKING, Protocol

from pydantic import JsonValue

from anthill.network.object_ref import ObjectRef
from anthill.evidence.epochs import ContextEpochs
from anthill.evidence.status import CoverageCompleteness, EvidenceOrigin, ObservationStatus
from anthill.network.read_types import ObjectType
from anthill.contracts.errors import ContractViolation
from anthill.network.errors import UnsupportedCapability
from anthill.evidence.records import EvaluationContext, EvidenceRecord, VersionAnchor
from anthill.evidence.observation_records import ObservationRecord, observation_version_scope
from anthill.topology.relations import (
    EndpointRef,
    NetworkRelationType,
    ObjectFingerprint,
    OpenTopologyRelation,
    PremiseStatus,
    RELATION_SPECS,
    ReferenceAddressMatch,
    ReferenceAssociations,
    RelationOrigin,
    RelationPremise,
    RelationSemanticKey,
    RouteNextHopRef,
    TopologyNode,
    TopologyObjectRef,
    TopologySource,
    UnresolvedEndpoint,
    UnresolvedRef,
    object_fingerprint,
)
from anthill.topology.details import (
    RelationApplicability,
    RelationComposition,
    TopologyEdgeDetail,
    TopologySupport,
)
from anthill.evidence.applicability import (
    EvidenceApplicability,
    JointEvidenceKind,
    assess_applicability_detail,
    assess_bundle_compatibility,
)
from anthill.evidence.interpreter import RAW_CLI_PARSER_VERSION
from anthill.evidence.ledger import EvidenceInvalidation, InvalidationKind, source_observation_ids
from anthill.network.capabilities import CapabilityRegistry
from anthill.network.derivation import policy_binding_relation
from anthill.network.frr import READ_DEVICE_CONFIG, READ_LLDP_NEIGHBORS
from anthill.network.cli_topology import SOURCE_PREFIX, source_locator
from anthill.network.vrp_topology import FACT as VRP_TOPOLOGY_FACT, vrp_evidence_fact, vrp_facts

if TYPE_CHECKING:
    from anthill.network.inventory import AttestedInventory
    from anthill.topology.pool import TopologyPool

CURRENT = RelationApplicability.CURRENT
STALE = RelationApplicability.STALE
INVALIDATED = RelationApplicability.INVALIDATED
SUPERSEDED = RelationApplicability.SUPERSEDED
LLDP = NetworkRelationType.NEIGHBOR_REPORTED
BINDING = NetworkRelationType.ROUTE_MAP_BOUND_TO_PEER


class RelationEvidence(Protocol):
    def get(self, evidence_id: str) -> EvidenceRecord | None: ...

    def active_for_case(self, case_id: str) -> tuple[EvidenceRecord, ...]: ...


@dataclass(frozen=True, slots=True)
class EdgeUse:
    source: TopologySupport
    key: RelationSemanticKey
    left: TopologyObjectRef
    right: EndpointRef
    evidence: tuple[EvidenceRecord, ...]
    original_source: TopologyObjectRef
    original_target: EndpointRef
    attributes: Mapping[str, JsonValue]
    attribute_sources: Mapping[str, tuple[TopologySource, ...]]
    anchor: VersionAnchor | None = None
    observation: ObservationRecord | None = None

    trusted: bool = False
    open_semantics: OpenTopologyRelation | None = None
    resolves: str | None = None
    binding_refs: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class EdgeQuery:
    summary: TopologyEdgeDetail
    rows: tuple[EdgeUse, ...]


_ADDRESS_FIELDS = ("ip_addresses", "ip_address", "reported_ip_prefix", "configured_ip_prefixes")


def _local_context(label: str | None) -> str | None:
    if label is None or label.casefold() in {"unknown", "unspecified", "--", ""}:
        return None
    return label


@dataclass(frozen=True, slots=True)
class _ObservedAddress:
    node: TopologyNode
    reported_address: str
    context: str | None
    observations: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ReferenceAssociationView:
    """An index scoped to a single already-authorized topology selection."""

    reports: Mapping[str, tuple[RouteNextHopRef, TopologyObjectRef, tuple[str, ...]]]
    addresses: Mapping[str, tuple[_ObservedAddress, ...]]

    def reference_associations(
        self, report_ref: str, *, limit: int = 4,
    ) -> ReferenceAssociations | None:
        """No result for unavailable, unaddressed, resolved or formally ambiguous reports."""
        item = self.reports.get(report_ref)
        if item is None:
            return None
        report, source, roots = item
        assert report.next_hop is not None
        local = _local_context(report.routing_context)
        matches = [
            match for match in self.addresses.get(report.next_hop, ())
            if match.node.object != source
        ]

        def status(match: _ObservedAddress):
            remote = _local_context(match.context)
            if remote is None or local is None:
                return "UNKNOWN"
            if remote == local:
                return "LOCAL_LABELS_EQUAL_UNVERIFIED"
            if match.node.object.identity.get("device") == report.observer:
                return "INCOMPATIBLE_LOCAL_CONTEXT"
            # Routing-instance labels belong to observers, not to a global namespace.
            return "LOCAL_LABELS_DIFFER_UNVERIFIED"

        matches.sort(key=lambda m: (
            status(m) == "INCOMPATIBLE_LOCAL_CONTEXT", object_fingerprint(m.node.object),
            m.context or "", m.reported_address,
        ))
        count = len({match.node.id for match in matches})
        selected = []
        for match in matches[:max(0, min(limit, 4))]:
            assert isinstance(match.node.object, ObjectRef)
            selected.append(ReferenceAddressMatch(
                endpoint=match.node.object.model_copy(deep=True), endpoint_ref=match.node.id,
                basis="ADDRESS_EQUALITY",
                reported_address=match.reported_address, endpoint_routing_context=match.context,
                scope_status=status(match), address_observation_refs=match.observations[:4],
                omitted_address_sources=max(0, len(match.observations) - 4),
            ))
        return ReferenceAssociations(
            report_ref=report_ref, reference=report.model_copy(deep=True), resolution="UNRESOLVED",
            match_status=(
                "NO_VISIBLE_MATCH" if count == 0 else
                "ONE_ADDRESS_MATCH" if count == 1 else "MULTIPLE_ADDRESS_MATCHES"
            ),
            report_observation_refs=roots[:4], omitted_report_sources=max(0, len(roots) - 4),
            matches=tuple(selected), omitted_matches=len(matches) - len(selected),
        )


@dataclass(frozen=True, slots=True)
class TopologySelection:
    """One authorized query of the current graph, including transient premises."""

    edges: tuple[EdgeQuery, ...]
    nodes: tuple[TopologyNode, ...] = ()

    # Populated only by select_topology after per-attribute source and applicability checks.
    address_observations: Mapping[tuple[str, str], tuple[str, ...]] = field(default_factory=dict)

    def reference_association_view(self) -> ReferenceAssociationView:
        """Derive weak matches without registering graph or citation identities."""
        reports = {}
        for group in self.edges:
            if group.summary.resolution != "UNRESOLVED":
                continue
            current = tuple(
                row for row in group.rows if row.source.applicability is CURRENT
                and row.source.edge_ref == group.summary.id
            )
            if not current:
                continue
            first = current[0]
            roots = tuple(sorted({root for row in current for root in row.source.observation_refs}))
            if roots and isinstance(first.original_target, RouteNextHopRef) and first.original_target.next_hop:
                reports[group.summary.id] = first.original_target, first.original_source, roots

        index: dict[str, list[_ObservedAddress]] = defaultdict(list)
        if reports:
            gateways = {report.next_hop for report, _, _ in reports.values()}
            for node in self.nodes:
                if not isinstance(node.object, ObjectRef) or node.object.object_type is not ObjectType.INTERFACE:
                    continue
                values: dict[tuple[str, str, str | None], set[str]] = defaultdict(set)
                for name in _ADDRESS_FIELDS:
                    sources = self.address_observations.get((node.id, name), ())
                    if not sources:
                        continue
                    value = node.attributes.get(name)
                    for item in value if isinstance(value, list) else (value,):
                        address = item.get("address") if isinstance(item, dict) else item
                        if not isinstance(address, str):
                            continue
                        try:
                            ip = str(ip_interface(address).ip)
                        except ValueError:
                            continue
                        if ip not in gateways:
                            continue
                        scope = item.get("routing_context") if isinstance(item, dict) else None
                        values[ip, address, scope if isinstance(scope, str) else None].update(sources)
                for (ip, address, context), roots in values.items():
                    index[ip].append(_ObservedAddress(node, address, context, tuple(sorted(roots))))
        return ReferenceAssociationView(reports, {ip: tuple(entries) for ip, entries in index.items()})

    def reference_associations(
        self, report_ref: str, *, limit: int = 4,
    ) -> ReferenceAssociations | None:
        return self.reference_association_view().reference_associations(report_ref, limit=limit)

    def citation_basis(self) -> dict[str, dict]:
        basis = {node.id: node.model_dump(mode="json", exclude={"id"}) for node in self.nodes}
        for edge in self.edges:
            current = tuple(row for row in edge.rows if row.source.applicability is CURRENT)
            if current:
                basis[edge.summary.id] = edge_detail(current, (), ()).model_dump(
                    mode="json", exclude={"id", "conflicting_relation_refs", "compositions"},
                )
        return basis

    def find_interface_address(
        self, address: str, device: str | None, routing_context: str | None,
    ) -> list[dict]:
        try:
            wanted = str(ip_address(address))
            fields = _ADDRESS_FIELDS
        except ValueError:
            if not re.fullmatch(r"(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}", address):
                raise ContractViolation("INVALID_TOPOLOGY_ADDRESS") from None
            wanted, fields = address.lower(), ("mac_address",)
        matches = []
        for node in self.nodes:
            if node.object.object_type is not ObjectType.INTERFACE or (
                device is not None and node.object.identity.get("device") != device
            ):
                continue
            attributes = {}
            for name in fields:
                value = node.attributes.get(name)
                values = value if isinstance(value, list) else [value]
                kept = []
                for item in values:
                    context = item.get("routing_context") if isinstance(item, dict) else None
                    candidate = item.get("address") if isinstance(item, dict) else item
                    if not isinstance(candidate, str) or (routing_context is not None and routing_context != context):
                        continue
                    try:
                        comparable = candidate.lower() if name == "mac_address" else str(ip_interface(candidate).ip)
                    except ValueError:
                        continue
                    if comparable == wanted:
                        kept.append(item)
                if kept:
                    attributes[name] = kept if isinstance(value, list) else kept[0]
            if attributes:
                matches.append({
                    "id": node.id, "object": node.object.model_dump(mode="json"),
                    "attributes": attributes,
                    "attribute_sources": {
                        name: [source.model_dump(mode="json") for source in node.attribute_sources[name]]
                        for name in attributes
                    },
                })
        return matches

    def find_reported_next_hops(
        self, address: str, device: str | None, routing_context: str | None,
    ) -> list[TopologyEdgeDetail]:
        """Return scoped reference reports, separately from established address attributes."""
        try:
            wanted = str(ip_address(address))
        except ValueError:
            return []
        matches = []
        for group in self.edges:
            current = tuple(row for row in group.rows if row.source.applicability is CURRENT)
            if not current or not isinstance(ref := current[0].original_target, RouteNextHopRef):
                continue
            if (
                ref.next_hop == wanted and (device is None or device == ref.observer)
                and (routing_context is None or routing_context == ref.routing_context)
            ):
                matches.append(edge_detail(current, (), ()))
        return matches

    def select_edges(
        self, *, mode: str, device: str | None, relation_type: str | None,
        offset: int, edge_ref: str | None,
    ) -> tuple[TopologyEdgeDetail, ...]:
        def matches(edge: EdgeQuery) -> bool:
            detail = edge.summary
            if edge_ref and detail.id != edge_ref:
                return False
            if not any(row.source.applicability is CURRENT for row in edge.rows):
                return False
            if device and not any(
                endpoint.identity.get(key, "").upper() == device
                for endpoint in (detail.source_object, detail.target_object)
                for key in ("device", "reported_device", "reporter")
            ):
                return False
            kind = detail.relation_type
            if detail.open_semantics is not None:
                # The neighborhood view may show an incident open association,
                # but does not confer canonical adjacency/dependency semantics.
                return mode != "GET_DEPENDENCIES" and (
                    relation_type is None
                    or relation_type.lower().replace("-", "_").removeprefix("open:")
                    == detail.open_semantics.label
                )
            spec = RELATION_SPECS[kind]
            if mode == "GET_NEIGHBORS" and kind not in {
                "NEIGHBOR_REPORTED", "PHYSICAL_LINK", "REPORTED_CONNECTIVITY",
            }:
                return False
            if mode == "GET_DEPENDENCIES" and spec.kind.value != "CONFIG_DEPENDENCY" and kind not in {
                "BGP_PEER_ON_DEVICE", "VRRP_INSTANCE_ON_INTERFACE", "VLAN_CONFIGURED_ON_INTERFACE",
            }:
                return False
            return relation_type is None or kind == relation_type.upper()

        matches_in_scope = (edge for edge in self.edges if matches(edge))
        bounds = (0, 1) if edge_ref else (offset, offset + 13)
        return tuple(
            edge_detail(
                tuple(row for row in edge.rows if row.source.applicability is CURRENT),
                edge.summary.conflicting_relation_refs, edge.summary.compositions,
                offset=offset if edge_ref else 0,
            )
            for edge in islice(matches_in_scope, *bounds)
            if not edge_ref or offset == 0 or offset < max(
                sum(row.source.applicability is CURRENT for row in edge.rows),
                len(edge.summary.conflicting_relation_refs), len(edge.summary.compositions),
            )
        )


def original_report_proof(row: dict) -> dict:
    """Drop only derived resolution from an independently cited raw report."""
    original = row.get("reported_target") or row.get("target_object")
    if not isinstance(original, dict) or original.get("kind") not in {
        "REPORTED_ENDPOINT", "RIB_NEXT_HOP",
    }:
        return row
    return {
        **{key: value for key, value in row.items()
           if key not in {"reported_target", "resolution", "binding_refs"}},
        "target_object": original,
    }


def object_within_devices(
    endpoint: EndpointRef, devices: frozenset[str], *, known_devices: frozenset[str] | None = None,
) -> bool:
    # A reporter-scoped label can describe an unresolved external endpoint.
    # A known device still requires device authority even when named in a local report.
    external_label = (
        known_devices is not None and (
            isinstance(endpoint, UnresolvedRef) or (
                endpoint.object_type is ObjectType.INTERFACE
                and endpoint.identity.keys() == {"reporter", "reported_device", "name"}
            )
        )
        and endpoint.identity["reported_device"].upper() not in known_devices
    )
    return all(
        value.upper() in devices or (key == "reported_device" and external_label)
        for key, value in endpoint.identity.items()
        if key in {"device", "reported_device", "reporter", "source_device", "target_device"}
    )


def select_topology(
    *,
    topology: TopologyPool,
    observations: Sequence[ObservationRecord],
    ledger: RelationEvidence,
    capabilities: CapabilityRegistry,
    epochs: ContextEpochs,
    inventories: Sequence[AttestedInventory] = (),
    permits: Callable[[ObservationRecord], bool] | None = None,
    devices: frozenset[str] | None = None,
    known_devices: frozenset[str] | None = None,
    invalidations: Callable[[str], Sequence[EvidenceInvalidation]] | None = None,
    evaluated_at: datetime | None = None,
    raw_material: Callable[[str], str | None] | None = None,
) -> TopologySelection:
    case_id = topology.case_id
    now = evaluated_at or datetime.now(UTC)
    by_observation = {row.observation_id: row for row in observations if row.case_id == case_id}
    active = {row.evidence_id: row for row in ledger.active_for_case(case_id)}
    parsed_vrp = {}
    aliases: dict[tuple[str, str, str, str], dict[tuple[str, str], set[str]]] = {}
    for inventory in inventories:
        if (
            epochs.config_epoch is None
            or inventory.config_epoch != epochs.config_epoch
            or (
                epochs.config_epoch.startswith("clab:")
                and not epochs.config_epoch.startswith(f"clab:{inventory.lab_name}:")
            )
        ):
            continue
        for alias in inventory.endpoint_aliases:
            if (alias.valid_from and now < alias.valid_from) or (
                alias.valid_until and now >= alias.valid_until
            ):
                continue
            alias_root = by_observation.get(alias.observation_id)
            if (
                alias_root is None
                or alias_root.operation != READ_LLDP_NEIGHBORS
                or alias_root.payload.get("config_epoch") != inventory.config_epoch
                or alias_root.device.upper() != alias.reporter
            ):
                continue
            key = (
                alias.observation_id,
                alias.reporter,
                alias.reported_device.upper(),
                alias.reported_interface,
            )
            targets = aliases.setdefault(key, {})
            targets.setdefault((alias.device, alias.interface), set()).add(inventory.source_ref)

    def evidence_status(
        record: EvidenceRecord,
        *,
        config_only: bool,
    ) -> tuple[RelationApplicability, str | None]:
        if record.evidence_id not in active:
            events = invalidations(record.evidence_id) if invalidations else ()
            if any(event.kind is InvalidationKind.RELIABILITY for event in events):
                return INVALIDATED, "SOURCE_UNRELIABLE"
            if any(event.kind is InvalidationKind.SUPERSEDED for event in events):
                return SUPERSEDED, "SOURCE_REPLACED"
            return INVALIDATED, "SOURCE_INACTIVE"
        if record.fact.get("kind") == VRP_TOPOLOGY_FACT:
            root = by_observation.get(record.observation_id)
            if root is None or raw_material is None or raw_material(record.evidence_id) != root.observation_id:
                return INVALIDATED, "RAW_SOURCE_UNAVAILABLE"
            if root.observation_id not in parsed_vrp:
                parsed_vrp[root.observation_id] = vrp_facts(root)
            if (
                vrp_evidence_fact(record, root, parsed_vrp[root.observation_id]) is None
                or record.version != material_anchor(root)
            ):
                return INVALIDATED, "VRP_SOURCE_MISMATCH"
            if config_only:
                return (
                    (CURRENT, None) if epochs.config_epoch and record.version.config_epoch == epochs.config_epoch
                    else (STALE, "RELATION_VERSION_MISMATCH")
                )
            return _observation_status(root, epochs)
        if record.fact.get("kind") == "raw_cli":
            root = by_observation.get(record.observation_id)
            if (
                root is None or root.case_id != case_id
                or root.operation != record.fact.get("source_operation", record.capability)
                or root.request is None or not root.matches_request(root.request)
                or root.device.upper() != str(record.fact.get("device", "")).upper()
                or root.raw_archive_status != "AVAILABLE"
                or not any(ref.stream == "stdout" and ref.captured_bytes for ref in root.raw_output_refs)
                or record.fact.get("raw_output_refs") != [
                    ref.model_dump(mode="json") for ref in root.raw_output_refs
                ]
                or record.version.observed_at != root.collected_at
            ):
                return INVALIDATED, "RAW_SOURCE_UNAVAILABLE"
            if record.parser_version != RAW_CLI_PARSER_VERSION:
                return STALE, "RAW_CAPTURE_VERSION_UNSUPPORTED"
            if (record.version.config_epoch, record.version.state_epoch) != (
                root.payload.get("config_epoch"), root.payload.get("state_epoch")
            ):
                return STALE, "RAW_SOURCE_VERSION_MISMATCH"
            return _observation_status(root, epochs)
        if record.capability is None:
            return STALE, "CAPABILITY_UNKNOWN"
        try:
            capability = capabilities.get(record.capability)
        except UnsupportedCapability:
            return STALE, "CAPABILITY_UNAVAILABLE"
        evaluation = EvaluationContext(
            config_epoch=epochs.config_epoch,
            state_epoch=epochs.state_epoch,
            semantic_model_version=capability.semantic_model_version,
        )
        status, reason = assess_applicability_detail(
            record,
            evaluation,
            case_id=case_id,
            subject_key=record.subject_key,
            parser_version=capability.parser_version,
            config_only=config_only,
        )
        return (CURRENT if status is EvidenceApplicability.APPLICABLE else STALE, reason)

    def source_material(
        evidence_refs: Sequence[str],
        observation_refs: Sequence[str],
    ) -> tuple[tuple[EvidenceRecord, ...], tuple[str, ...]] | None:
        evidence = tuple(
            row
            for ref in evidence_refs
            if (row := active.get(ref) or ledger.get(ref)) is not None and row.case_id == case_id
        )
        roots = tuple(sorted(source_observation_ids(evidence) | set(observation_refs)))
        if permits and any(
            (root := by_observation.get(ref)) is None or not permits(root) for ref in roots
        ):
            return None
        return evidence, roots

    def lifecycle(
        evidence: tuple[EvidenceRecord, ...],
        roots: tuple[str, ...],
        anchor: VersionAnchor | None,
        *,
        config_only: bool,
        missing: bool,
    ) -> tuple[RelationApplicability, tuple[str, ...]]:
        checks = [
            evidence_status(row, config_only=config_only)
            for row in evidence
        ]
        if missing:
            checks.append((INVALIDATED, "SOURCE_UNAVAILABLE"))
        evidence_roots = source_observation_ids(evidence)
        for ref in roots:
            if ref not in evidence_roots:
                root = by_observation.get(ref)
                checks.append(_observation_status(root, epochs))
        if anchor is not None:
            if (
                epochs.config_epoch
                and anchor.config_epoch
                and epochs.config_epoch != anchor.config_epoch
            ) or (
                not config_only
                and epochs.state_epoch
                and anchor.state_epoch
                and epochs.state_epoch != anchor.state_epoch
            ):
                checks.append((STALE, "RELATION_VERSION_MISMATCH"))
        if not checks:
            return STALE, ("NO_VERSIONED_OBSERVATION",)
        for status in (INVALIDATED, SUPERSEDED, STALE, CURRENT):
            if any(result is status for result, _ in checks):
                return status, tuple(dict.fromkeys(reason for _, reason in checks if reason))
        raise AssertionError("unrecognized relation applicability")

    def project_endpoint(
        endpoint: EndpointRef, roots: tuple[str, ...],
    ) -> tuple[EndpointRef, tuple[str, ...], bool]:
        if not isinstance(endpoint, UnresolvedRef) and endpoint.object_type is not ObjectType.INTERFACE:
            return endpoint, (), False
        identity = endpoint.identity
        targets: dict[tuple[str, str], set[str]] = {}
        for root in roots:
            candidates = aliases.get((
                root, identity.get("reporter", ""), identity.get("reported_device", "").upper(),
                identity.get("name", ""),
            ), {})
            for target, references in candidates.items():
                targets.setdefault(target, set()).update(references)
        if len(targets) != 1:
            return (
                endpoint,
                tuple(sorted({ref for refs in targets.values() for ref in refs})),
                (len(targets) > 1),
            )
        (device, interface), refs = next(iter(targets.items()))
        resolved = ObjectRef(
            object_type=ObjectType.INTERFACE, identity={"device": device, "name": interface},
        )
        return resolved, tuple(sorted(refs)), False

    def material_status(
        material: TopologySource, *, config_only: bool,
    ) -> tuple[tuple[EvidenceRecord, ...], tuple[str, ...], VersionAnchor | None,
               RelationApplicability, tuple[str, ...]] | None:
        declared = material.origin in (RelationOrigin.USER_REPORTED, RelationOrigin.LAB_DECLARED)
        if declared:
            return (), (), None, CURRENT, ()
        refs: list[str] = []
        observation_refs: list[str] = []
        for ref in material.refs:
            if ref.startswith(SOURCE_PREFIX):
                locator = source_locator(ref)
                if (
                    material.origin is not RelationOrigin.OBSERVATION_DERIVED or locator is None
                    or raw_material is None or raw_material(ref) != locator[0]
                ):
                    return None
                observation_refs.append(locator[0])
            elif ref.startswith(("span:", "receipt:")):
                if raw_material is None or not (root := raw_material(ref)):
                    return None
                observation_refs.append(root)
            elif ref.startswith(("observation:", "obs:")):
                observation_refs.append(ref.removeprefix("observation:"))
            elif material.origin is RelationOrigin.AGENT_PROPOSED and (
                (row := active.get(ref)) is not None and row.fact.get("kind") == "raw_cli"
            ):
                if raw_material is None or not (root := raw_material(ref)):
                    return None
                observation_refs.append(root)
                refs.append(ref)
            else:
                refs.append(ref)
        matched = source_material(refs, observation_refs)
        if matched is None:
            return None
        evidence, roots = matched
        if material.validation is not None and (
            raw_material is None
            or any(raw_material(locator) not in roots for locator in material.validation.locators)
        ):
            return None
        root = by_observation.get(roots[0]) if len(roots) == 1 else None
        anchor = evidence[0].version if evidence else material_anchor(root) if root else None
        status, reasons = lifecycle(
            evidence, roots, anchor, config_only=config_only, missing=len(evidence) != len(refs),
        )
        return evidence, roots, anchor, status, reasons

    def visible_attributes(entity, *, config_only: bool = False, observed_addresses=None):
        attributes, visible = {}, {}
        for name, value in entity.attributes.items():
            sources = []
            for source in entity.attribute_sources.get(name, ()):
                status = material_status(source, config_only=config_only and name != "reported_port_state")
                if status is None or status[3] is not CURRENT:
                    continue
                sources.append(source)
                if observed_addresses is not None and name in _ADDRESS_FIELDS and status[1]:
                    observed_addresses.setdefault((entity.id, name), set()).update(status[1])
            if sources:
                attributes[name] = value
                visible[name] = tuple(sources)
        return attributes, visible

    rows: list[EdgeUse] = []
    for edge in topology.edges.values():
        initial_left, initial_right = topology.endpoints(edge)
        kind = edge.relation_type
        config_only = kind in (BINDING, NetworkRelationType.VLAN_CONFIGURED_ON_INTERFACE)
        attrs, attribute_sources = visible_attributes(edge, config_only=config_only)
        for material in edge.sources:
            resolved = material_status(material, config_only=config_only)
            if resolved is None:
                continue
            evidence, roots, anchor, status, reasons = resolved
            left, left_refs, left_conflict = project_endpoint(initial_left, roots)
            right, right_refs, right_conflict = project_endpoint(initial_right, roots)
            if left == right:
                left, right, left_conflict = initial_left, initial_right, True
            if not edge.directed:
                left, right = sorted((left, right), key=object_fingerprint)
            source = TopologySupport(
                edge_ref=edge.id, origin=material.origin, applicability=status,
                reasons=(*reasons, *(("IDENTITY_CONFLICT",) if left_conflict or right_conflict else ())),
                observation_refs=roots,
                evidence_refs=tuple(row.evidence_id for row in evidence),
                alias_refs=tuple(dict.fromkeys((*left_refs, *right_refs))),
                declared_source_refs=material.refs if material.origin in (
                    RelationOrigin.USER_REPORTED, RelationOrigin.LAB_DECLARED,
                ) else (),
                material_refs=tuple(dict.fromkeys((
                    *material.refs, *(material.validation.locators if material.validation else ()),
                ))),
                validation_rule=material.validation.rule if material.validation else None,
                validated_fields=material.validation.fields if material.validation else (),
            )
            rows.append(EdgeUse(
                source, (edge.semantic_relation, object_fingerprint(left), object_fingerprint(right)),
                left, right, evidence, initial_left, initial_right, attrs, attribute_sources, anchor=anchor,
                observation=by_observation.get(roots[0]) if len(roots) == 1 else None,
                trusted=edge.open_semantics is None and _is_trusted(
                    edge.semantic_relation, source, evidence, initial_left, initial_right,
                ),
                open_semantics=edge.open_semantics, resolves=edge.resolves,
            ))

    if devices is not None:
        rows = [
            row for row in rows
            if all(object_within_devices(endpoint, devices, known_devices=known_devices) for endpoint in (
                row.left, row.right, row.original_target,
            ))
        ]

    bindings: dict[str, list[EdgeUse]] = defaultdict(list)
    for row in rows:
        if row.resolves is not None and row.source.applicability is CURRENT:
            bindings[row.resolves].append(row)
    resolved_rows = []
    for row in rows:
        candidates = bindings.get(row.source.edge_ref, ())
        if not candidates or not isinstance(row.original_target, UnresolvedEndpoint):
            resolved_rows.append(row)
            continue
        choices = {object_fingerprint(entry.right): entry.right for entry in candidates}
        if not isinstance(row.right, UnresolvedEndpoint):
            choices[object_fingerprint(row.right)] = row.right
        refs = tuple(dict.fromkeys(entry.source.edge_ref for entry in candidates))
        chosen = next(iter(choices.values())) if len(choices) == 1 else row.original_target
        source = row.source if len(choices) == 1 else row.source.model_copy(update={
            "reasons": tuple(dict.fromkeys((*row.source.reasons, "IDENTITY_CONFLICT"))),
        })
        resolved_rows.append(replace(
            row, right=chosen, source=source,
            key=(row.key[0], row.key[1], object_fingerprint(chosen)), binding_refs=refs,
        ))
    rows = resolved_rows

    usable_evidence = (
        row
        for row in active.values()
        if row.capability == READ_DEVICE_CONFIG
        and row.fact.get("kind") in ("route_map_sequence", "prefix_list")
        and (
            permits is None
            or ((root := by_observation.get(row.observation_id)) is not None and permits(root))
        )
        and evidence_status(row, config_only=True)[0] is CURRENT
    )
    reverse_reads: dict[str, list[ObservationRecord]] = defaultdict(list)
    for observation in by_observation.values():
        if observation.operation == READ_LLDP_NEIGHBORS and (not permits or permits(observation)):
            reverse_reads[observation.device.upper()].append(observation)
    lldp_evidence: dict[str, list[EvidenceRecord]] = defaultdict(list)
    for record in active.values():
        if (
            record.capability == READ_LLDP_NEIGHBORS
            and evidence_status(
                record,
                config_only=False,
            )[0]
            is CURRENT
        ):
            lldp_evidence[record.observation_id].append(record)
    nodes = []
    address_observations = {}
    for node in topology.nodes.values():
        if devices is not None and not object_within_devices(node.object, devices, known_devices=known_devices):
            continue
        sources = tuple(
            source for source in node.sources
            if (status := material_status(source, config_only=False)) is not None and status[3] is CURRENT
        )
        if sources:
            attributes, attribute_sources = visible_attributes(node, observed_addresses=address_observations)
            nodes.append(node.model_copy(deep=True, update={
                "attributes": attributes, "sources": sources, "attribute_sources": attribute_sources,
            }))
    return TopologySelection(
        _organize(rows, usable_evidence, reverse_reads, lldp_evidence), tuple(nodes),
        {key: tuple(sorted(roots)) for key, roots in address_observations.items()},
    )


def material_anchor(root: ObservationRecord) -> VersionAnchor:
    def epoch(key: str) -> str | None:
        value = root.payload.get(key)
        return value if isinstance(value, str) and value else None

    return VersionAnchor(
        observed_at=root.collected_at,
        config_epoch=epoch("config_epoch"),
        state_epoch=epoch("state_epoch"),
        version_scope=observation_version_scope(root),
        collection_started_at=root.collection_started_at,
        collection_ended_at=root.collection_ended_at,
    )


def _observation_status(
    root: ObservationRecord | None,
    epochs: ContextEpochs,
) -> tuple[RelationApplicability, str | None]:
    if root is None:
        return INVALIDATED, "OBSERVATION_UNAVAILABLE"
    if root.status is not ObservationStatus.SUCCEEDED and not (
        root.raw_archive_status == "AVAILABLE"
        and root.exit_code == 0
        and root.query_dispatched is not False
    ):
        return INVALIDATED, "OBSERVATION_UNUSABLE"
    anchor = material_anchor(root)
    if all(
        (
            epochs.config_epoch,
            epochs.state_epoch,
            anchor.config_epoch,
            anchor.state_epoch,
        )
    ) and (anchor.config_epoch, anchor.state_epoch) == (epochs.config_epoch, epochs.state_epoch):
        return CURRENT, None
    return STALE, "OBSERVATION_VERSION_UNALIGNED"


def _binding_slot(row: EdgeUse) -> tuple[str, ...] | None:
    if (
        row.key[0] != BINDING.value
        or row.left.object_type is not ObjectType.ROUTING_POLICY
        or row.right.object_type is not ObjectType.BGP_PEER
    ):
        return None
    policy, peer = row.left.identity, row.right.identity
    common = tuple(peer.get(key, "") for key in ("device", "vrf", "afi_safi"))
    if (
        not all(common)
        or not peer.get("peer")
        or not policy.get("policy_name")
        or common != tuple(policy.get(key, "") for key in ("device", "vrf", "afi_safi"))
        or policy.get("stage") not in ("bgp_import", "bgp_export")
    ):
        return None
    return (*common, peer["peer"], policy["stage"])


def _joint(
    left: EdgeUse,
    right: EdgeUse,
    kind: JointEvidenceKind,
) -> bool:
    bundle = (*left.evidence, *right.evidence)
    if not left.evidence or not right.evidence:
        return False
    if kind is JointEvidenceKind.CROSS_DEVICE_TRANSIENT and (
        any(row.version.version_scope is None for row in bundle)
        or len({row.version.version_scope for row in bundle}) != 2
    ):
        return False
    return assess_bundle_compatibility(bundle, kind=kind) is EvidenceApplicability.APPLICABLE


def _organize(
    rows: Sequence[EdgeUse],
    config_evidence: Iterable[EvidenceRecord],
    reverse_reads: dict[str, list[ObservationRecord]],
    lldp_evidence: dict[str, list[EvidenceRecord]],
) -> tuple[EdgeQuery, ...]:
    endpoint_keys: dict[str, set[RelationSemanticKey]] = defaultdict(set)
    trusted_endpoint_keys: dict[str, set[RelationSemanticKey]] = defaultdict(set)
    for row in rows:
        if row.source.applicability is CURRENT:
            ref = row.source.edge_ref
            endpoint_keys[ref].add(row.key)
            if row.trusted:
                trusted_endpoint_keys[ref].add(row.key)
    def qualify_identity(row: EdgeUse) -> EdgeUse:
        ref = row.source.edge_ref
        trusted_keys = trusted_endpoint_keys.get(ref, ())
        if len(trusted_keys or endpoint_keys[ref]) > 1:
            return replace(
                row, left=row.original_source, right=row.original_target, trusted=False,
                source=row.source.model_copy(update={
                    "reasons": tuple(dict.fromkeys((*row.source.reasons, "IDENTITY_CONFLICT"))),
                }),
            )
        if trusted_keys and row.key not in trusted_keys:
            # Keep separately qualified authorized material for display, but
            # do not let a proposal veto the independently supported alias.
            return replace(row, source=row.source.model_copy(update={
                "reasons": tuple(dict.fromkeys((*row.source.reasons, "UNQUALIFIED_IDENTITY_CONFLICT"))),
            }))
        return row

    rows = tuple(qualify_identity(row) for row in rows)
    by_key: dict[RelationSemanticKey, list[EdgeUse]] = defaultdict(list)
    bindings: dict[tuple[str, ...], list[EdgeUse]] = defaultdict(list)
    physical_endpoints: dict[ObjectFingerprint, list[EdgeUse]] = defaultdict(list)
    for row in rows:
        by_key[row.key].append(row)
        if row.key[0] == NetworkRelationType.PHYSICAL_LINK.value and row.source.applicability is CURRENT:
            for endpoint in row.key[1:]:
                physical_endpoints[endpoint].append(row)
        if row.trusted and (slot := _binding_slot(row)) is not None:
            bindings[slot].append(row)
    config: dict[str, list[EvidenceRecord]] = defaultdict(list)
    for evidence in config_evidence:
        config[evidence.observation_id].append(evidence)
    groups: list[EdgeQuery] = []
    by_edge: dict[str, list[EdgeUse]] = defaultdict(list)
    for row in rows:
        by_edge[row.source.edge_ref].append(row)
    for members in by_edge.values():
        trusted = tuple(row for row in members if row.trusted)
        key = (trusted or members)[0].key
        alternatives = [
            alternative
            for row in members
            if (slot := _binding_slot(row)) is not None
            for alternative in bindings[slot]
            if alternative.key != key
            and row.trusted
            and _joint(row, alternative, JointEvidenceKind.CONFIG_SNAPSHOT)
        ]
        alternatives.extend(
            other for row in members
            if row.key[0] == NetworkRelationType.PHYSICAL_LINK.value and row.source.applicability is CURRENT
            for endpoint in row.key[1:]
            for other in physical_endpoints[endpoint]
            if other.source.edge_ref != row.source.edge_ref
        )
        conflicts = tuple(dict.fromkeys(row.source.edge_ref for row in alternatives))
        compositions = _compositions(
            key,
            trusted,
            by_key,
            config,
            conflicts,
            reverse_reads,
            lldp_evidence,
        )
        groups.append(EdgeQuery(edge_detail(members, conflicts, compositions, limit=None), tuple(members)))
    return tuple(groups)


def _is_trusted(
    kind: str,
    source: TopologySupport,
    evidence: Sequence[EvidenceRecord],
    original_source: TopologyObjectRef,
    original_target: EndpointRef,
) -> bool:
    if (
        source.origin is not RelationOrigin.OBSERVATION_DERIVED
        or source.applicability is not CURRENT
        or not evidence
        or any(row.fact.get("kind") == "raw_cli" for row in evidence)
    ):
        return False
    if kind == BINDING.value:
        return any(
            (binding := policy_binding_relation(row)) is not None
            and binding.source_object == original_source and binding.target_object == original_target
            for row in evidence
        )
    if kind == LLDP.value:
        return any(
            row.capability == READ_LLDP_NEIGHBORS and row.origin is EvidenceOrigin.OBSERVED_STATE
            for row in evidence
        )
    return kind == NetworkRelationType.PHYSICAL_LINK.value


def _compositions(
    key: RelationSemanticKey,
    trusted: Sequence[EdgeUse],
    groups: dict[RelationSemanticKey, list[EdgeUse]],
    config: dict[str, list[EvidenceRecord]],
    conflicts: tuple[str, ...],
    reverse_reads: dict[str, list[ObservationRecord]],
    lldp_evidence: dict[str, list[EvidenceRecord]],
) -> tuple[RelationComposition, ...]:
    if not trusted:
        return ()
    if key[0] == LLDP.value:
        opposite = groups.get((key[0], key[2], key[1]), ())
        current = next(
            (
                (left, right)
                for left in trusted
                for right in opposite
                if right.trusted
                and _joint(left, right, JointEvidenceKind.CROSS_DEVICE_TRANSIENT)
                and set(left.source.observation_refs).isdisjoint(right.source.observation_refs)
            ),
            None,
        )
        support = current or (trusted[0],)
        refs = tuple(row.source.edge_ref for row in support)
        return (
            RelationComposition(
                kind="RECIPROCAL_LLDP_REPORTS",
                supporting_relation_refs=refs,
                required_premises=(
                    RelationPremise(
                        requirement="Current report from the local interface",
                        status=PremiseStatus.SATISFIED,
                        relation_refs=refs[:1],
                        observation_refs=support[0].source.observation_refs,
                        evidence_refs=support[0].source.evidence_refs,
                    ),
                    _reverse_premise(support[0], current[1] if current else None, reverse_reads, lldp_evidence),
                ),
            ),
        )
    if key[0] != BINDING.value:
        return ()
    compositions = tuple(
        {
            (
                composition.prefix_list,
                composition.route_map_sequence,
                composition.required_premises[0].status,
            ): composition
            for row in trusted
            for composition in _config_compositions(row, config, conflicts)
        }.values()
    )

    if compositions:
        return compositions
    binding_ref = trusted[0].source.edge_ref
    return (
        RelationComposition(
            kind="BGP_ROUTE_MAP_PREFIX_LIST_REFERENCE",
            supporting_relation_refs=(binding_ref,),
            required_premises=(
                RelationPremise(
                    requirement="Uncontested explicit BGP policy binding",
                    status=PremiseStatus.UNKNOWN if conflicts else PremiseStatus.SATISFIED,
                    relation_refs=(binding_ref, *conflicts[:4]),
                ),
                RelationPremise(
                    requirement="An explicit prefix-list reference in the bound policy snapshot",
                    status=PremiseStatus.UNKNOWN,
                    reason="CONFIG_REFERENCE_UNAVAILABLE",
                ),
            ),
        ),
    )


def _reverse_premise(
    local: EdgeUse,
    reciprocal: EdgeUse | None,
    reads: dict[str, list[ObservationRecord]],
    evidence: dict[str, list[EvidenceRecord]],
) -> RelationPremise:
    reciprocal_refs = (reciprocal.source.edge_ref,) if reciprocal is not None else ()
    requirement = "Reverse report with resolved endpoints and joint applicability"
    target = local.right.identity
    device, interface = target.get("device"), target.get("name")
    reverse = reads.get(device or "", ())
    if not device or not interface:
        reason = "REVERSE_ENDPOINT_UNRESOLVED"
    elif not reverse:
        reason = "REVERSE_QUERY_NOT_OBSERVED"
    elif all(row.status is not ObservationStatus.SUCCEEDED for row in reverse):
        reason = "REVERSE_QUERY_FAILED"
    else:
        # Complete, jointly applicable tables can show absence of a report on a port.
        # This premise measures the report coverage, not the underlying network link.
        statuses: list[tuple[EvidenceRecord, bool]] = []
        for observation in reverse:
            for record in evidence.get(observation.observation_id, ()):
                entries = record.fact.get("adjacencies")
                if (
                    record.coverage.completeness is CoverageCompleteness.COMPLETE
                    and isinstance(entries, list)
                    and all(isinstance(entry, dict) for entry in entries)
                    and record.version.version_scope is not None
                    and all(
                        row.version.version_scope is not None
                        and row.version.version_scope != record.version.version_scope
                        for row in local.evidence
                    )
                    and assess_bundle_compatibility(
                        (*local.evidence, record),
                        kind=JointEvidenceKind.CROSS_DEVICE_TRANSIENT,
                    )
                    is EvidenceApplicability.APPLICABLE
                ):
                    statuses.append(
                        (
                            record,
                            any(entry.get("local_interface") == interface for entry in entries),
                        )
                    )
        absent = next((record for record, listed in statuses if not listed), None)
        present = any(listed for _, listed in statuses)
        if absent is not None:
            contested = bool(reciprocal_refs) or present
            return RelationPremise(
                requirement=requirement,
                status=PremiseStatus.UNKNOWN if contested else PremiseStatus.REFUTED,
                reason=(
                    "REVERSE_TABLE_REPORTS_CONFLICT"
                    if contested
                    else "REVERSE_INTERFACE_NOT_LISTED_IN_APPLICABLE_TABLE"
                ),
                relation_refs=reciprocal_refs,
                observation_refs=(absent.observation_id,),
                evidence_refs=(absent.evidence_id,),
            )
        if reciprocal is not None:
            return RelationPremise(
                requirement=requirement,
                status=PremiseStatus.SATISFIED,
                relation_refs=reciprocal_refs,
                observation_refs=reciprocal.source.observation_refs,
                evidence_refs=reciprocal.source.evidence_refs,
            )
        reason = "REVERSE_SCOPE_TIME_OR_ENDPOINT_MATCH_UNCONFIRMED"
    return RelationPremise(
        requirement=requirement,
        status=PremiseStatus.UNKNOWN,
        reason=reason,
        observation_refs=tuple(row.observation_id for row in reverse[-4:]),
    )


def _config_compositions(
    binding: EdgeUse,
    config: dict[str, list[EvidenceRecord]],
    conflicts: tuple[str, ...],
) -> Iterable[RelationComposition]:
    for evidence in binding.evidence:
        for sequence in config.get(evidence.observation_id, ()):
            fact = sequence.fact
            match = fact.get("match")
            identity = binding.left.identity
            if not (
                fact.get("kind") == "route_map_sequence"
                and sequence.origin is EvidenceOrigin.EXPLICIT_CONFIG
                and sequence.source_span is not None
                and fact.get("route_map") == identity.get("policy_name")
                and all(
                    fact.get(k) == identity.get(k) for k in ("device", "vrf", "afi_safi", "stage")
                )
                and isinstance(match, dict)
                and match.get("kind") == "PREFIX_LIST_REF"
                and isinstance(name := match.get("name"), str)
                and isinstance(number := fact.get("sequence"), int)
                and assess_bundle_compatibility(
                    (evidence, sequence),
                    kind=JointEvidenceKind.CONFIG_SNAPSHOT,
                )
                is EvidenceApplicability.APPLICABLE
            ):
                continue
            refs = (binding.source.edge_ref,)
            definition = next(
                (
                    row.evidence_id
                    for row in config[evidence.observation_id]
                    if row.fact.get("kind") == "prefix_list"
                    and row.fact.get("name") == name
                    and row.fact.get("device") == identity.get("device")
                    and row.fact.get("afi_safi") == identity.get("afi_safi")
                    and row.origin is EvidenceOrigin.EXPLICIT_CONFIG
                    and row.source_span is not None
                    and assess_bundle_compatibility(
                        (evidence, sequence, row),
                        kind=JointEvidenceKind.CONFIG_SNAPSHOT,
                    )
                    is EvidenceApplicability.APPLICABLE
                ),
                None,
            )
            yield RelationComposition(
                kind="BGP_ROUTE_MAP_PREFIX_LIST_REFERENCE",
                supporting_relation_refs=refs,
                prefix_list=name,
                route_map_sequence=number,
                required_premises=(
                    RelationPremise(
                        requirement="Uncontested explicit BGP policy binding",
                        status=PremiseStatus.UNKNOWN if conflicts else PremiseStatus.SATISFIED,
                        relation_refs=(*refs, *conflicts[:4]),
                    ),
                    RelationPremise(
                        requirement="Explicit route-map sequence references the prefix-list",
                        status=PremiseStatus.SATISFIED,
                        evidence_refs=(sequence.evidence_id,),
                    ),
                    RelationPremise(
                        requirement="Prefix-list definition in the same configuration snapshot",
                        status=PremiseStatus.SATISFIED if definition else PremiseStatus.UNKNOWN,
                        evidence_refs=(definition,) if definition else (),
                    ),
                ),
            )


def edge_detail(
    rows: Sequence[EdgeUse],
    conflicts: tuple[str, ...],
    compositions: tuple[RelationComposition, ...],
    *, offset: int = 0, limit: int | None = 4,
) -> TopologyEdgeDetail:
    ordered = sorted(rows, key=lambda row: (row.source.applicability is not CURRENT, not row.trusted))
    first = ordered[0]
    report = first.original_target if isinstance(first.original_target, UnresolvedEndpoint) else None
    resolution = None
    if report is not None:
        resolution = (
            "AMBIGUOUS" if "IDENTITY_CONFLICT" in first.source.reasons
            else "UNRESOLVED" if isinstance(first.right, UnresolvedEndpoint)
            else "RESOLVED"
        )
    stop = offset + limit if limit is not None else max(len(ordered), len(conflicts), len(compositions))
    return TopologyEdgeDetail(
        id=first.source.edge_ref,
        relation_type="OPEN" if first.open_semantics is not None else first.key[0],
        open_semantics=first.open_semantics,
        source_object=first.left.model_copy(deep=True),
        target_object=first.right.model_copy(deep=True),
        reported_target=report if resolution != "UNRESOLVED" else None,
        resolution=resolution,
        basis=(
            "DERIVED" if first.resolves else "REPORTED" if report is not None else
            "DECLARED" if (
                first.source.origin in {RelationOrigin.USER_REPORTED, RelationOrigin.LAB_DECLARED}
                or first.key[0] in {BINDING.value, NetworkRelationType.VLAN_CONFIGURED_ON_INTERFACE}
            ) else None
        ),
        resolves=first.resolves,
        binding_refs=first.binding_refs,
        attributes=first.attributes,
        attribute_sources=first.attribute_sources,
        sources=tuple(row.source for row in ordered[offset:stop]),
        omitted_sources=max(0, len(ordered) - stop),
        conflicting_relation_refs=conflicts[offset:stop],
        omitted_conflicts=max(0, len(conflicts) - stop),
        compositions=compositions[offset:stop],
        omitted_compositions=max(0, len(compositions) - stop),
    )
