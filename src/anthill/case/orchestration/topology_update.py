"""Validate and commit one authorized Scoping update."""

import re
from collections.abc import Callable, Collection
from typing import TYPE_CHECKING

from pydantic import JsonValue

from anthill.contracts.claims import ObjectRef
from anthill.contracts.enums import CaseStatus, ObjectType, ObservationStatus
from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.contracts.observations import ObservationRecord
from anthill.contracts.relations import RelationOrigin, TopologyEdge, TopologyNode, TopologySource
from anthill.contracts.scopes import InvestigationScope
from anthill.contracts.topology_update import TopologyUpdate
from anthill.evidence.ledger import source_observation_ids
from anthill.network.context import canonical_object, compare_sources, update_attributes
from anthill.network.topology_query import material_anchor, object_within_devices
from anthill.network.vrp_topology import FACT as VRP_TOPOLOGY_FACT

if TYPE_CHECKING:
    from anthill.case.evidence_access import EvidenceAccess
    from anthill.case.orchestration.session import DiagnosisSession
    from anthill.case.sqlite_store import DomainTransaction


def commit_topology_update(
    session: "DiagnosisSession", update: TopologyUpdate, *,
    access: "EvidenceAccess | None", delivered_evidence: Collection[str],
    visible_refs: Collection[str], devices: frozenset[str],
    permits: Callable[[ObservationRecord], bool], delegation_id: str,
    advance_footprint: Callable[[tuple[ObservationRecord, ...]], InvestigationScope] | None = None,
) -> dict[str, JsonValue]:
    if session.store is None:
        raise ContractViolation("TOPOLOGY_STORE_UNAVAILABLE")
    original = session.network_context
    graph = original.model_copy(deep=True)
    allowed = set(visible_refs)
    aliases: dict[str, str] = {}
    observed = {row.observation_id: row for row in session.committed_observations}
    evidence = {row.evidence_id: row for row in session.ledger.active_for_case(graph.case_id)}
    material_roots: dict[str, tuple[str, ...]] = {}
    removed: list[str] = []
    removals: list[dict[str, JsonValue]] = []
    topology_sources = access.topology_sources() if access is not None else None

    def bind(alias: str | None, ref: str, field: str) -> None:
        if alias is None:
            return
        if not re.fullmatch("[A-Za-z][A-Za-z0-9_-]{0,63}", alias) or alias in aliases:
            raise ContractViolation(f"TOPOLOGY_ALIAS_INVALID at {field}.ref")
        aliases[alias] = ref

    def current(row: ObservationRecord | None) -> bool:
        return (
            row is not None and row.case_id == graph.case_id
            and row.status is ObservationStatus.SUCCEEDED
            and permits(row) and row.device.upper() in devices
            and (row.payload.get("config_epoch"), row.payload.get("state_epoch"))
            == (session.epochs.config_epoch, session.epochs.state_epoch)
        )

    def delivered(ref: str, field: str) -> tuple[str, ...]:
        record = evidence.get(ref)
        if record is not None and record.fact.get("kind") != "raw_cli":
            roots = tuple(sorted(source_observation_ids((record,))))
            if not roots or any(
                (row := observed.get(root)) is None or not permits(row) or row.device.upper() not in devices
                for root in roots
            ):
                raise PermissionDenied(f"TOPOLOGY_SOURCE_UNAVAILABLE at {field}: outside current authorization")
            if not all(current(observed.get(root)) for root in roots):
                raise ContractViolation(f"TOPOLOGY_SOURCE_UNAVAILABLE at {field}: stale or inapplicable source")
            if ref not in delivered_evidence:
                raise ContractViolation(
                    f"TOPOLOGY_SOURCE_UNAVAILABLE at {field}: source metadata is not a delivered fact. "
                    "Use a displayed fact from evidence_summary or inspect authorized evidence."
                )
            if record.fact.get("stdout_digest") is not None and (
                topology_sources is None or topology_sources(ref) != record.observation_id
            ):
                raise ContractViolation(f"TOPOLOGY_SOURCE_UNAVAILABLE at {field}: archive or scope no longer matches")
            if (digest := record.fact.get("archive_digest")) is not None and (
                not isinstance(digest, str) or access is None or not access.projection_is_current(record)
                or not access.permits_topology_window(record.observation_id, digest)
            ):
                raise ContractViolation(f"TOPOLOGY_SOURCE_UNAVAILABLE at {field}")
            material_roots[ref] = roots
            return (ref,)
        if ref.startswith("ev:") and session.ledger.get(ref) is not None and record is None:
            raise ContractViolation(f"TOPOLOGY_SOURCE_UNAVAILABLE at {field}: evidence is invalidated")
        if access is not None and ref.startswith("span:"):
            span, row = access.resolve_span(ref, field, delivered=True)
            if current(row) and access.permits_topology_window(row.observation_id, span.blob_digest):
                material_roots[ref] = (row.observation_id,)
                return (ref,)
        if re.fullmatch(r"(?:[0-9a-f]{32}|[0-9a-f]{64})", ref):
            ref = f"receipt:{ref}"
        if ref.startswith("receipt:") and not re.fullmatch(r"receipt:(?:[0-9a-f]{32}|[0-9a-f]{64})", ref):
            raise ContractViolation(f"TOPOLOGY_SOURCE_UNAVAILABLE at {field}: malformed Receipt. Copy source_ref.")
        if access is not None and ref.startswith(("receipt:", "obs:")):
            refs = access.delivered_answer_receipts(ref)
            if ref.startswith("obs:") and len(refs) > 1:
                raise ContractViolation(f"TOPOLOGY_SOURCE_WINDOW_AMBIGUOUS at {field}")
            for confirmed in refs:
                receipt = access.confirmed_stdout_receipt(confirmed)
                if receipt is None or not current(observed.get(receipt.observation_id)):
                    raise ContractViolation(f"TOPOLOGY_SOURCE_UNAVAILABLE at {field}: stale or outside authorization")
                if topology_sources is None or topology_sources(confirmed) != receipt.observation_id:
                    raise ContractViolation(f"TOPOLOGY_SOURCE_UNAVAILABLE at {field}: archive no longer matches")
                material_roots[confirmed] = (receipt.observation_id,)
            if refs:
                return refs
            detail = access.topology_receipt_problem(ref) if ref.startswith("receipt:") else (
                "No eligible window was delivered for the observation. Use a delivered source_ref."
            )
            raise ContractViolation(f"TOPOLOGY_SOURCE_UNAVAILABLE at {field}: {detail}")
        raise ContractViolation(
            f"TOPOLOGY_SOURCE_UNAVAILABLE at {field}: use a delivered fact ID, source_ref or retained span."
        )

    def basis(refs: Collection[str], field: str) -> TopologySource:
        if not refs:
            raise ContractViolation(f"TOPOLOGY_SOURCE_REQUIRED at {field}: supply a non-empty applicable basis")
        resolved = tuple(sorted({
            item for index, ref in enumerate(refs)
            for item in delivered(ref, f"{field}.basis_refs[{index}]")
        }))
        return TopologySource(origin=RelationOrigin.AGENT_PROPOSED, refs=resolved)

    def default_basis(proposal) -> Collection[str]:
        return proposal.basis_refs if "basis_refs" in proposal.model_fields_set else update.basis_refs

    def attributes_only(proposal) -> bool:
        return (
            "basis_refs" not in proposal.model_fields_set
            and proposal.attributes.keys() <= proposal.attribute_basis.keys()
            and (bool(proposal.attributes) or not update.basis_refs)
        )

    def source_devices(source: TopologySource) -> set[str]:
        return {
            observed[root].device.upper()
            for ref in source.refs for root in material_roots.get(ref, ())
        }

    def locate(ref: str):
        if ref in evidence:
            return evidence[ref].version
        roots = material_roots.get(ref, ())
        if not roots and topology_sources is not None:
            if root := topology_sources(ref):
                roots = (root,)
        if not roots and ref.startswith(("obs:", "observation:")):
            roots = (ref.removeprefix("observation:"),)
        row = observed.get(roots[0]) if len(roots) == 1 else None
        return material_anchor(row) if row is not None else None

    def lookup(ref: str, field: str) -> str:
        actual = aliases.get(ref, ref)
        if actual not in allowed:
            raise ContractViolation(f"TOPOLOGY_REF_UNAVAILABLE at {field}")
        return actual

    def endpoints(refs: Collection[str], field: str) -> tuple[ObjectRef, ...]:
        actual = tuple(lookup(ref, field) for ref in refs)
        if any(ref not in graph.nodes for ref in actual):
            raise ContractViolation(f"TOPOLOGY_NODE_REQUIRED at {field}")
        return tuple(graph.nodes[ref].object for ref in actual)

    known_devices = session.inventory.devices | session.case.task.denied_read_devices

    def check_scope(objects: tuple[ObjectRef, ...], source: TopologySource, field: str, *, local=False):
        owners = {owner for obj in objects if (owner := obj.identity.get("device") or obj.identity.get("reporter"))}
        roots = source_devices(source)
        if (
            any(not object_within_devices(obj, devices, known_devices=known_devices) for obj in objects)
            or not roots or not roots <= devices or (owners and not owners & roots)
            or (local and owners != roots)
        ):
            expected = ", ".join(sorted(owners & devices))
            detail = f": basis_refs must match device(s) {expected}" if expected else ""
            if local and expected and roots and roots <= devices:
                detail += (". Cite this device for local attributes. Keep cross-device comparisons "
                           "separate and cite both devices.")
            raise PermissionDenied(f"TOPOLOGY_SOURCE_SCOPE_MISMATCH at {field}{detail}")

    def put_attributes(
        entity: TopologyNode | TopologyEdge, proposal, source: TopologySource | None,
        objects: tuple[ObjectRef, ...], field: str,
    ) -> None:
        if set(proposal.attribute_basis) - set(proposal.attributes):
            raise ContractViolation(f"TOPOLOGY_ATTRIBUTE_UNKNOWN at {field}.attribute_basis")
        updates = {}
        for name, value in proposal.attributes.items():
            if not name.strip():
                raise ContractViolation(f"TOPOLOGY_ATTRIBUTE_EMPTY at {field}.attributes")
            if name.strip().casefold().startswith(("route_hints:", "open:")):
                raise ContractViolation(f"TOPOLOGY_ATTRIBUTE_RESERVED at {field}.attributes.{name}")
            evidence_source = (
                basis(proposal.attribute_basis[name], f"{field}.attributes.{name}")
                if name in proposal.attribute_basis else source
            )
            if evidence_source is None:
                raise ContractViolation(f"TOPOLOGY_SOURCE_REQUIRED at {field}.attributes.{name}")
            check_scope(
                objects, evidence_source, f"{field}.attributes.{name}",
                local=isinstance(entity, TopologyNode),
            )
            updates[name] = (value, evidence_source)
        attributes, sources, _ = update_attributes(entity, updates, locate)
        replacement = entity.model_copy(update={"attributes": attributes, "attribute_sources": sources})
        if isinstance(entity, TopologyNode):
            graph.nodes[entity.id] = replacement
        else:
            graph.edges[entity.id] = replacement

    for index, item in enumerate(update.objects):
        field = f"objects[{index}]"
        default_refs = default_basis(item)
        if item.node_ref is not None:
            [ref] = endpoints((item.node_ref,), f"{field}.node_ref")
        else:
            assert item.object_type is not None
            ref = ObjectRef(object_type=item.object_type, identity=dict(item.identity))
            if not ({"device", "reporter"} & ref.identity.keys()) and ref.object_type in (
                ObjectType.INTERFACE, ObjectType.VLAN, ObjectType.VRRP_INSTANCE,
            ):
                owners = source_devices(basis(default_refs, field))
                if len(owners) == 1:
                    ref.identity["device"] = next(iter(owners))
            try:
                ref = canonical_object(ref)
            except (ValueError, ContractViolation) as exc:
                raise ContractViolation(f"TOPOLOGY_IDENTITY_INVALID at {field}: {exc}") from exc
        node_id = graph.node_id(ref)
        existing = graph.nodes.get(node_id) if node_id in allowed else None
        if existing is not None and attributes_only(item):
            node = existing
            material = None
        else:
            if not default_refs:
                owner = ref.identity.get("device") or ref.identity.get("reporter")
                detail = f": basis_refs required for {owner}" if owner in devices else ""
                raise ContractViolation(f"TOPOLOGY_SOURCE_REQUIRED at {field}{detail}")
            material = basis(default_refs, field)
            check_scope((ref,), material, field, local=True)
            node = graph.put_node(ref, material)
        allowed.add(node.id)
        bind(item.ref, node.id, field)
        put_attributes(node, item, material, (ref,), field)

    for index, item in enumerate(update.relations):
        field = f"relations[{index}]"
        source, target = lookup(item.source, f"{field}.source"), lookup(item.target, f"{field}.target")
        objects = endpoints((item.source, item.target), field)
        edge_id = graph.edge_id(item.relation_type, source, target)
        existing = graph.edges.get(edge_id) if edge_id in allowed else None
        if existing is not None and attributes_only(item):
            edge = existing
            material = None
        else:
            material = basis(default_basis(item), field)
            check_scope(objects, material, field)
            try:
                edge = graph.put_edge(item.relation_type, source, target, material)
            except ValueError as exc:
                raise ContractViolation(f"TOPOLOGY_ENDPOINT_INVALID at {field}: {exc}") from exc
        allowed.add(edge.id)
        bind(item.ref, edge.id, field)
        put_attributes(edge, item, material, objects, field)

    for index, item in enumerate(update.removals):
        field = f"removals[{index}]"
        ref = lookup(item.ref, field)
        entity = graph.nodes.get(ref) or graph.edges.get(ref)
        if entity is None:
            raise ContractViolation(f"TOPOLOGY_REF_UNAVAILABLE at {field}")
        material = basis(item.basis_refs, field)
        objects = (entity.object,) if isinstance(entity, TopologyNode) else graph.endpoints(entity)
        check_scope(objects, material, field)
        for material_ref in material.refs:
            record = evidence.get(material_ref)
            if record is not None and record.fact.get("kind") == VRP_TOPOLOGY_FACT:
                raise ContractViolation(f"TOPOLOGY_REMOVAL_REQUIRES_COMPLETE_MATERIAL at {field}")
            for root in material_roots[material_ref]:
                observation = observed[root]
                stdout = next((ref for ref in observation.raw_output_refs if ref.stream == "stdout"), None)
                if observation.truncated or (stdout and (stdout.truncated or not stdout.capture_complete)):
                    raise ContractViolation(f"TOPOLOGY_REMOVAL_REQUIRES_COMPLETE_MATERIAL at {field}")
                if stdout and not material_ref.startswith("ev:"):
                    coverage = access.stdout_coverage(root, expected_digest=stdout.digest) if access else None
                    if coverage is None or coverage["unread_ranges"]:
                        raise ContractViolation(f"TOPOLOGY_REMOVAL_REQUIRES_DELIVERED_COVERAGE at {field}")
        support = entity.attribute_sources.get(item.attribute, ()) if item.attribute else entity.sources
        if compare_sources(support, material, locate) != 1:
            raise ContractViolation(f"TOPOLOGY_REMOVAL_REQUIRES_CURRENT_MATERIAL at {field}")
        removals.append({
            "ref": ref, "attribute": item.attribute, "reason": item.reason,
            "material_refs": list(material.refs),
        })
        if item.attribute:
            replacement = entity.model_copy(update={
                "attributes": {key: value for key, value in entity.attributes.items() if key != item.attribute},
                "attribute_sources": {key: value for key, value in entity.attribute_sources.items()
                                      if key != item.attribute},
            })
            (graph.nodes if isinstance(entity, TopologyNode) else graph.edges)[ref] = replacement
        elif isinstance(entity, TopologyEdge):
            del graph.edges[ref]
        else:
            incident = [edge.id for edge in graph.edges.values() if ref in (edge.source, edge.target)]
            if not set(incident) <= allowed:
                raise PermissionDenied(f"TOPOLOGY_REMOVAL_OUTSIDE_SCOPE at {field}")
            for edge_ref in incident:
                del graph.edges[edge_ref]
                allowed.discard(edge_ref)
                removed.append(edge_ref)
            del graph.nodes[ref]
        if item.attribute is None:
            allowed.discard(ref)
            removed.append(ref)

    changed = {
        ref for old, new in ((original.nodes, graph.nodes), (original.edges, graph.edges))
        for ref, row in new.items() if old.get(ref) != row
    }
    receipt: dict[str, JsonValue] = {
        "status": "COMMITTED", "refs": dict(aliases),
        "topology_refs": sorted(changed), "removed_refs": sorted(removed),
    }
    if graph == original:
        return {**receipt, "status": "NO_CHANGE"}
    scope = session.scope
    if advance_footprint and changed:
        graph_roots = {
            root for ref in changed
            for entity in (graph.nodes.get(ref) or graph.edges[ref],)
            for source in (*entity.sources, *(
                source for entries in entity.attribute_sources.values() for source in entries
            ))
            for material in source.refs for root in material_roots.get(material, ())
        }
        scope = advance_footprint(tuple(observed[root] for root in sorted(graph_roots)))

    successor = session.case.advance(CaseStatus.RUNNING)

    def persist(tx: "DomainTransaction") -> None:
        session.require_current_read_context(tx, tuple(ref for ref in material_roots if ref in evidence))
        for ref, roots in material_roots.items():
            if tx.invalidations(graph.case_id, ref):
                raise ContractViolation("TOPOLOGY_SOURCE_CHANGED")
            if any(tx.observation(graph.case_id, root) != observed[root] for root in roots):
                raise ContractViolation("TOPOLOGY_SOURCE_CHANGED")
            if ref.startswith(("span:", "receipt:")) and (
                topology_sources is None or not topology_sources(ref)
            ):
                raise ContractViolation("TOPOLOGY_SOURCE_CHANGED")
        tx.replace(successor, session.case.revision)
        tx.replace_topology(original, graph)
        if scope != session.scope:
            tx.replace_scope(scope, session.scope.revision)

    session.trace.append(
        "scoping_topology_committed", {
            **receipt, "delegation_id": delegation_id,
            "topology_nodes_added": sorted(graph.nodes.keys() - original.nodes.keys()),
            "topology_edges_added": sorted(graph.edges.keys() - original.edges.keys()),
            "topology_attributes_changed": graph.changed_attributes(original),
            "removals": removals,
        }, commit=persist,
    )
    session.case, session.network_context = successor, graph
    session.scope = scope
    return receipt
