"""Validate and commit one authorized Scoping update."""

import re
from collections.abc import Callable, Collection
from typing import TYPE_CHECKING

from pydantic import JsonValue

from anthill.case.context import add_context_needs, resolve_context_need
from anthill.case.need_evaluation import NeedEvaluationContext, evaluate_context_need
from anthill.contracts.claims import ObjectRef
from anthill.contracts.context import CaseLead
from anthill.contracts.enums import CaseStatus, ObjectType, ObservationStatus
from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.contracts.observations import ObservationRecord
from anthill.contracts.relations import NetworkRelationType, RelationOrigin, TopologyEdge, TopologyNode, TopologySource
from anthill.contracts.scopes import ContextNeedKind, ContextNeedProposal, InvestigationScope
from anthill.contracts.topology_update import TopologyNeedProposal, TopologyUpdate
from anthill.evidence.ledger import source_observation_ids
from anthill.network.context import canonical_object, compare_sources, topology_id, update_attributes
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
    context = session.case_context
    allowed = set(visible_refs)
    aliases: dict[str, str] = {}
    leads = {lead.id: lead for lead in context.leads}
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

    def check_scope(objects: tuple[ObjectRef, ...], source: TopologySource, field: str, *, local=False):
        owners = {owner for obj in objects if (owner := obj.identity.get("device") or obj.identity.get("reporter"))}
        roots = source_devices(source)
        if (
            any(not object_within_devices(obj, devices) for obj in objects)
            or not roots or not roots <= devices or (owners and not owners & roots)
            or (local and owners != roots)
        ):
            expected = ", ".join(sorted(owners & devices))
            detail = f": basis_refs must match device(s) {expected}" if expected else ""
            if local and expected and roots and roots <= devices:
                detail += (". Cite this device for local attributes. For a cross-device comparison, "
                           "submit a Lead citing both devices.")
            raise PermissionDenied(f"TOPOLOGY_SOURCE_SCOPE_MISMATCH at {field}{detail}")

    def put_lead(statement: str, objects: tuple[ObjectRef, ...], refs: tuple[str, ...]) -> str:
        ref = topology_id("lead", graph.case_id, statement, [obj.model_dump(mode="json") for obj in objects])
        if (existing := leads.get(ref)) is not None:
            refs = tuple(dict.fromkeys((*existing.basis_refs, *refs)))
            if refs == existing.basis_refs:
                return ref
        leads[ref] = CaseLead(id=ref, statement=statement, objects=objects, basis_refs=refs)
        return ref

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
        attributes, sources, conflicts = update_attributes(entity, updates, locate)
        for name in conflicts:
            refs = tuple(dict.fromkeys(ref for source in sources[name] for ref in source.refs))
            put_lead(f"Resolve conflicting current observations of {name}.", objects, refs)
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
        if edge.relation_type is NetworkRelationType.PHYSICAL_LINK:
            for other in graph.edges.values():
                if other.id == edge.id or other.relation_type is not edge.relation_type:
                    continue
                if {edge.source, edge.target} & {other.source, other.target}:
                    conflict_objects = (*objects, *graph.endpoints(other))
                    if all(object_within_devices(obj, devices) for obj in conflict_objects):
                        by_node = {graph.node_id(obj): obj for obj in conflict_objects}
                        put_lead(
                            "Resolve competing physical links reported for an interface.",
                            tuple(by_node[key] for key in sorted(by_node)),
                            tuple(dict.fromkeys(
                                ref for support in (*other.sources, material) for ref in support.refs
                            )),
                        )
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

    for index, item in enumerate(update.leads):
        field = f"leads[{index}]"
        objects = (*endpoints(item.object_refs, f"{field}.object_refs"), *item.objects)
        if any(not object_within_devices(obj, devices) for obj in objects):
            raise PermissionDenied(f"TOPOLOGY_LEAD_OUTSIDE_SCOPE at {field}")
        refs = default_basis(item)
        source = basis(refs, field) if refs or "basis_refs" in item.model_fields_set else None
        if source:
            check_scope(objects, source, field)
        ref = put_lead(item.statement, objects, source.refs if source else ())
        bind(item.ref, ref, field)
    for ref in update.close_leads:
        actual = aliases.get(ref, ref)
        lead = leads.get(actual)
        if lead is None or any(not object_within_devices(obj, devices) for obj in lead.objects) or any(
            material_ref not in material_roots and (
                (anchor := locate(material_ref)) is None
                or anchor.config_epoch != session.epochs.config_epoch
                or anchor.state_epoch != session.epochs.state_epoch
            ) for material_ref in lead.basis_refs
        ):
            raise ContractViolation("TOPOLOGY_LEAD_UNAVAILABLE")
        leads[actual] = lead.model_copy(update={"status": "CLOSED"})

    for index, item in enumerate(update.context_need_updates):
        field = f"context_need_updates[{index}]"
        if isinstance(item, TopologyNeedProposal):
            objects = endpoints(item.object_refs, field)
            anchors = tuple(lookup(ref, field) for ref in item.object_refs)
            if any(hint.upper() in session.inventory.devices - devices for hint in item.related_object_hints):
                raise PermissionDenied(f"TOPOLOGY_NEED_OUTSIDE_SCOPE at {field}")
            hints = [obj.identity["device"] for obj in objects if "device" in obj.identity]
            if not hints and len(devices) == 1:
                hints.extend(devices)
            proposal = ContextNeedProposal.model_validate({
                **item.model_dump(exclude={"ref", "object_refs"}),
                "related_symptom_indices": item.related_symptom_indices or (
                    (0,) if len(session.case.task.goal.symptoms) == 1 else ()
                ),
                "related_object_hints": tuple(dict.fromkeys((*hints, *item.related_object_hints))),
            })
            addition = add_context_needs(context, (proposal,), source_refs=anchors)
            context = addition.context
            bind(item.ref, (addition.added or addition.skipped)[0], field)
            continue
        need = context.need(aliases.get(item.need_ref, item.need_ref))
        if need is None or need.terminal or need.kind is ContextNeedKind.INTENT_CLARIFICATION:
            raise ContractViolation(f"TOPOLOGY_NEED_UNAVAILABLE at {field}")
        targets = {hint.upper() for hint in need.related_object_hints if hint.upper() in session.inventory.devices}
        if targets - devices:
            raise PermissionDenied(f"TOPOLOGY_NEED_OUTSIDE_SCOPE at {field}")
        node_refs = set()
        material_refs = set()
        for ref in item.topology_refs:
            actual = lookup(ref, field)
            if actual in graph.nodes:
                node_refs.add(actual)
                materials = graph.nodes[actual].sources
            else:
                edge = graph.edges[actual]
                node_refs.update((edge.source, edge.target))
                materials = edge.sources
            material_refs.update(ref for source in materials for ref in source.refs)
        local = {graph.nodes[ref].object.identity.get("device") for ref in node_refs}
        anchors = {ref for ref in need.source_refs if ref.startswith("topology:node:")}
        if (targets and not targets & local) or (anchors and not anchors & node_refs):
            raise ContractViolation(f"TOPOLOGY_NEED_TARGET_MISMATCH at {field}")
        answer_revision = context.revision
        if item.completeness == "ANSWERED" and targets <= local and anchors <= node_refs:
            assessment = evaluate_context_need(
                need, topology=graph, ledger=session.ledger, inventory=session.inventory,
                context=NeedEvaluationContext(
                    config_epoch=session.epochs.config_epoch, state_epoch=session.epochs.state_epoch,
                ),
            )
            if assessment.sufficient and set(assessment.supporting_refs) <= material_refs:
                context = resolve_context_need(context, need.need_id, resolution_refs=assessment.supporting_refs)
                need = context.need(need.need_id)
                assert need is not None
        summary = {"answer_summary": item.answer, "answer_refs": tuple(sorted(material_refs))}
        if any(getattr(need, key) != value for key, value in summary.items()):
            if context.revision == answer_revision:
                summary["revision"] = need.revision + 1
                context = context.model_copy(update={"revision": context.revision + 1})
            context = context.model_copy(update={"needs": tuple(
                row.model_copy(update=summary) if row.need_id == need.need_id else row for row in context.needs
            )})

    if tuple(leads.values()) != context.leads:
        context = context.model_copy(update={"leads": tuple(leads.values()), "revision": context.revision + 1})
    changed = {
        ref for old, new in ((original.nodes, graph.nodes), (original.edges, graph.edges))
        for ref, row in new.items() if old.get(ref) != row
    }
    lead_refs = [ref for ref, row in leads.items() if row not in session.case_context.leads]
    receipt: dict[str, JsonValue] = {
        "status": "COMMITTED", "refs": dict(aliases),
        "topology_refs": sorted(changed), "removed_refs": sorted(removed),
        "lead_refs": lead_refs,
        "need_refs": [need.need_id for need in context.needs if need != session.case_context.need(need.need_id)],
    }
    if graph == original and context == session.case_context:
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
        tx.replace_context(context, session.case_context.revision)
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
    session.case, session.network_context, session.case_context = successor, graph, context
    session.scope = scope
    return receipt
