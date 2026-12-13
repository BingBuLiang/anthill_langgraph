"""Remove only visible graph elements superseded by complete, newer material."""

from collections.abc import Callable, Collection

from pydantic import JsonValue

from anthill.contracts.claims import ObjectRef
from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.contracts.evidence import EvidenceRecord
from anthill.contracts.observations import ObservationRecord
from anthill.contracts.relations import RelationOrigin, TopologyEdge, TopologyNode, TopologySource
from anthill.contracts.topology_update import DirectedRemovals
from anthill.evidence.topology_sources import require_removal_coverage
from anthill.topology.pool import TopologyPool, compare_sources
from anthill.topology.query import material_anchor, object_within_devices


def stage_topology_removals(
    original: TopologyPool, graph: TopologyPool, update: DirectedRemovals, *,
    visible_refs: Collection[str], devices: frozenset[str], known_devices: Collection[str],
    evidence: dict[str, EvidenceRecord], observed: dict[str, ObservationRecord],
    resolve: Callable[[Collection[str], str], dict[str, tuple[str, ...]]],
    topology_sources: Callable[[str], str | None] | None, stdout_coverage: Callable | None,
) -> tuple[dict[str, JsonValue], list[dict[str, JsonValue]], dict[str, tuple[str, ...]], set[str]]:
    """Stage the complete list on a private graph, never mutate the authoritative graph."""
    material_roots: dict[str, tuple[str, ...]] = {}
    allowed = set(visible_refs)
    removed: list[str] = []
    removals: list[dict[str, JsonValue]] = []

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

    def check_scope(objects: tuple[ObjectRef, ...], source: TopologySource, field: str):
        owners = {owner for obj in objects if (owner := obj.identity.get("device") or obj.identity.get("reporter"))}
        roots = source_devices(source)
        if (
            any(not object_within_devices(obj, devices, known_devices=known_devices) for obj in objects)
            or not roots or not roots <= devices or (owners and not owners & roots)
        ):
            expected = ", ".join(sorted(owners & devices))
            detail = f": basis_refs must match device(s) {expected}" if expected else ""
            raise PermissionDenied(f"TOPOLOGY_SOURCE_SCOPE_MISMATCH at {field}{detail}")

    for index, item in enumerate(update.removals):
        field = f"removals[{index}]"
        ref = item.ref
        entity = graph.nodes.get(ref) or graph.edges.get(ref)
        if ref not in allowed or entity is None:
            raise ContractViolation(f"TOPOLOGY_REF_UNAVAILABLE at {field}")
        selected = resolve(item.basis_refs, field)
        material_roots.update(selected)
        material = TopologySource(origin=RelationOrigin.AGENT_PROPOSED, refs=tuple(sorted(selected)))
        objects = (entity.object,) if isinstance(entity, TopologyNode) else graph.endpoints(entity)
        check_scope(objects, material, field)
        require_removal_coverage(
            selected, field, evidence=evidence, observed=observed, stdout_coverage=stdout_coverage,
        )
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
        "status": "COMMITTED",
        "topology_refs": sorted(changed), "removed_refs": sorted(removed),
    }
    if graph == original:
        receipt["status"] = "NO_CHANGE"
    graph_roots = {
        root for ref in changed
        for entity in (graph.nodes.get(ref) or graph.edges[ref],)
        for source in (*entity.sources, *(
            source for entries in entity.attribute_sources.values() for source in entries
        ))
        for material in source.refs for root in material_roots.get(material, ())
    }
    return receipt, removals, material_roots, graph_roots
