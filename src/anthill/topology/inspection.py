"""Structural views over already-authorized topology and delivery facts."""

from collections.abc import Callable
from json import dumps
from re import fullmatch
from time import monotonic

from pydantic import JsonValue

from anthill.contracts.enums import ObjectType
from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.contracts.evidence import EvidenceRecord
from anthill.contracts.evidence_access import QueryTopologyAction
from anthill.contracts.paths import PathQuery, PathResult
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.evidence.references import ReferenceIssue
from anthill.network.path_reconstruction import reconstruct_path
from anthill.reasoning.versions import bind_delivered_version, canonical_ref
from anthill.topology.query import TopologySelection, object_within_devices
from anthill.topology.versions import (
    present_topology_versions,
    project_topology_material,
    topology_version,
)


def inspect_topology(
    query: QueryTopologyAction, *, offset: int, device: str | None, devices: frozenset[str],
    relations: Callable[[], TopologySelection], path_query: Callable[[PathQuery], PathResult] | None,
    delivered: dict[str, set[int | str]], cursor: Callable[[int], str],
) -> dict[str, JsonValue]:
    coverage = "CURRENT_CASE_STRUCTURAL_KNOWLEDGE"
    if query.path_query is not None:
        if not all(object_within_devices(obj, devices) for obj in (
            query.path_query.start, query.path_query.target,
        ) if obj is not None):
            raise PermissionDenied("TOPOLOGY_PATH_OUTSIDE_SCOPE")
        if path_query is None:
            raise ContractViolation("PATH_QUERY_UNAVAILABLE")
        path = path_query(query.path_query)
        if query.path_query.kind.value == "ROUTE_CANDIDATE":
            interpretation = (
                "Positive scoped RIB candidates, not a forwarding path or negative lookup. "
                "Related route segments are separate local reports; a verified interface identity "
                "does not establish which routing instance would be used on ingress."
            ) if path.related_route_segments else (
                "Positive scoped RIB candidates, not a forwarding path or negative lookup."
            )
        elif query.path_query.kind.value.startswith("DATA_"):
            interpretation = "This data-plane query mode is not implemented; no structural fallback."
        elif path.completeness == "COMPLETE":
            interpretation = "This query found a structural path. Forwarding requires separate evidence."
        elif any(chain.reaches_target for chain in path.paths):
            interpretation = (
                "A candidate or partial path reaches the target in the available model. "
                "Neither a complete structure nor actual forwarding was established."
            )
        else:
            interpretation = (
                "This query did not establish a path to the target from currently accessible "
                "structural relationships. Actual forwarding remains unverified."
            )
        return {
            "mode": query.mode, "coverage": coverage, "path_kind": query.path_query.kind.value,
            "interpretation": interpretation,
            "path_result": path.model_dump(mode="json", exclude_defaults=True)
            | {"completeness": path.completeness},
        }
    selection = relations()
    if query.mode == "LIST_DEVICES":
        rows = [
            node.model_dump(mode="json", include={"id", "object"})
            for node in selection.nodes if node.object.object_type is ObjectType.DEVICE
            and (not device or node.object.identity.get("device") == device)
        ]
        return {
            "mode": query.mode, "coverage": coverage, "devices": rows[offset:offset + 12],
            "gap": None if rows else "NO_MATCH_IN_VISIBLE_KNOWLEDGE",
            "interpretation": (
                "Devices established in the currently accessible topology under the supplied "
                "filters. Consult the authorized device inventory for investigation candidates."
            ),
            "next_cursor": cursor(offset + 12) if len(rows) > offset + 12 else None,
        }
    if query.mode == "FIND_ADDRESS":
        assert query.address is not None
        rows = selection.find_interface_address(query.address, device, query.routing_context)
        reports = selection.find_reported_next_hops(query.address, device, query.routing_context)
        combined = [
            *(("nodes", row) for row in rows),
            *(("references", report.model_dump(mode="json", exclude_defaults=True))
              for report in reports),
        ]
        page = combined[offset:offset + 12]
        result = present_topology_versions({
            "mode": query.mode, "coverage": coverage,
            "nodes": [row for kind, row in page if kind == "nodes"],
            **({"references": [row for kind, row in page if kind == "references"]}
               if reports else {}),
            "next_cursor": (
                cursor(offset + 12) if len(combined) > offset + 12 else None
            ),
            "gap": None if combined else "NO_MATCH_IN_VISIBLE_KNOWLEDGE",
            "interpretation": (
                "Local addresses and scoped next-hop reports are separate. A next-hop reference "
                "is not a proven local address or a forwarding decision."
                if reports else "Reported local address candidates. Use GET_NODE for a citable topology view."
                if rows else
                "No matching local address is known in the currently accessible topology "
                "under the supplied filters and routing context. The address owner may "
                "still be unknown or uninvestigated."
            ),
        }, selection.citation_basis())
        if "references" in result:
            associations = selection.reference_association_view()
            rows = [
                row.model_dump(mode="json", exclude_defaults=True)
                for report in result["references"]
                if (row := associations.reference_associations(report["id"])) is not None
            ]
            if rows:
                result["reference_associations"] = rows
            reports_view = {"edges": result["references"]}
            present_topology_versions(reports_view, selection.citation_basis())
            project_topology_material(reports_view, compact=False)
        project_topology_material(result, compact=False)
        return result
    if query.mode == "GET_NODE":
        node = next((item for item in selection.nodes if item.id == query.node_ref), None)
        result = present_topology_versions({
            "mode": query.mode, "coverage": coverage,
            "node": node.model_dump(mode="json") if node else None,
            "gap": None if node else "NO_MATCH_IN_VISIBLE_KNOWLEDGE",
            **({} if node else {"interpretation": (
                "No matching node is known in the currently accessible topology."
            )}),
        }, selection.citation_basis())
        project_topology_material(result, compact=False)
        return result
    edge_ref = query.relation_ref
    if query.mode == "GET_RELATION_DETAIL" and edge_ref and "@" in edge_ref:
        canonical, _, _ = edge_ref.rpartition("@")
        if not fullmatch(r"topology:edge:[a-f0-9]{32}", canonical):
            raise ReferenceIssue("TOPOLOGY", "WRONG_TYPE", "relation_ref", edge_ref)
        # Filter authority before comparing the requested stamp. Never expose a
        # hidden row's version, and never substitute a newer version for the requested one.
        visible = selection.select_edges(
            mode=query.mode, device=None, relation_type=None, offset=0, edge_ref=canonical,
        )
        basis = selection.citation_basis().get(canonical) if visible else None
        if basis is None:
            if canonical in delivered:
                problem = ("STALE" if any(group.summary.id == canonical for group in selection.edges)
                           else "OUTSIDE_SCOPE")
                raise ReferenceIssue("TOPOLOGY", problem, "relation_ref", edge_ref)
            # An unrecognized version must not become an existence oracle for inaccessible rows.
            return {"mode": query.mode, "coverage": coverage,
                    "gap": "NO_MATCH_IN_VISIBLE_KNOWLEDGE", "edges": [], "next_cursor": None}
        edge_ref = bind_delivered_version(
            edge_ref, "relation_ref", current=topology_version(basis),
            delivered=delivered, request={}, kind="TOPOLOGY",
        )
    rows = selection.select_edges(
        mode=query.mode, device=device,
        relation_type=query.relation_type,
        offset=offset, edge_ref=edge_ref,
    )
    more = (
        bool(rows and any((rows[0].omitted_sources, rows[0].omitted_conflicts, rows[0].omitted_compositions)))
        if query.relation_ref else len(rows) > 12
    )
    page_size = 4 if query.relation_ref else 12
    result = present_topology_versions({
        "mode": query.mode,
        "coverage": coverage,
        "gap": None if rows else "NO_MATCH_IN_VISIBLE_KNOWLEDGE",
        **({} if rows else {"interpretation": (
            "No matching relationships are recorded in the currently accessible topology "
            "under the supplied filters. Actual connectivity remains unverified."
        )}),
        "edges": [
            {**row.model_dump(mode="json", exclude_defaults=True),
             "direction": "DIRECTED" if row.directed else "UNDIRECTED"}
            for row in rows[:12]
        ],
        "next_cursor": cursor(offset + page_size) if more else None,
    }, selection.citation_basis())
    project_topology_material(result, compact=False)
    return result


def topology_content_keys(details: dict) -> set[tuple]:
    """Stable entity identities for delivery statistics, independent of the selector."""
    rows = [
        *details.get("devices", ()), *details.get("edges", ()), *details.get("nodes", ()),
        *details.get("references", ()),
    ]
    if node := details.get("node"):
        rows.append(node)
    keys = {
        ("topology_entity", row["id"], dumps({name: (
            row[name]
        ) for name in (
            "object", "source_object", "target_object", "relation_type", "open_semantics", "attributes",
            "conflicting_relation_refs", "compositions", "resolution", "reported_target",
        ) if name in row}, sort_keys=True))
        for row in rows
    }
    if path := details.get("path_result"):
        related = path.get("related_route_segments", ())
        keys.update((
            "route_candidate", row["report_ref"], row["resolution"],
            dumps(row.get("resolved_endpoint"), sort_keys=True),
        ) for row in (
            *path.get("route_candidates", ()), *(segment["candidate"] for segment in related),
        ))
        keys.update((
            "related_route_segment", segment["after_report_ref"], segment["candidate"]["report_ref"],
            dumps(segment["ingress_endpoint"], sort_keys=True), segment["continuity"],
        ) for segment in related)
    if path and path.get("paths"):
        result = PathResult.model_validate(path)
        keys.add(("topology_path", result.completeness, tuple(
            (chain.completeness, chain.joint_applicability, tuple(
                (hop.start.model_dump_json(), hop.end.model_dump_json() if hop.end else "",
                 hop.prefix_list, hop.origin, hop.corroborated)
                for hop in chain.hops
            )) for chain in result.paths
        ), tuple((gap.reason, gap.frontier.model_dump_json()) for gap in result.gaps)))
    return keys


def query_path(
    requested: PathQuery, *, relations: Callable[[], TopologySelection],
    ledger: InMemoryEvidenceLedger, seconds: float, case_revision: int,
) -> PathResult:
    """Bind the current role's selection and case deadline to the existing path query."""
    deadline = monotonic() + max(0, seconds)

    def current_evidence(ref: str) -> EvidenceRecord | None:
        record = ledger.get(ref)
        return record if record is not None and not ledger.invalidations(ref) else None

    return reconstruct_path(
        requested, relations(), current_evidence, deadline=deadline,
    ).model_copy(update={"case_revision": case_revision})


def recalled_structure(projection: TopologySelection, ref: str) -> dict | None:
    """Select the requested visible version, including visible relation endpoints."""
    canonical = canonical_ref(ref)
    versions = projection.citation_basis()
    basis = versions.get(canonical)
    if basis and (canonical == ref or ref == f"{canonical}@{topology_version(basis)}"):
        selected = [node for node in projection.nodes if node.id == canonical]
        edges = projection.select_edges(
            mode="GET_RELATION_DETAIL", device=None, relation_type=None,
            offset=0, edge_ref=canonical,
        ) if not selected else ()
        if edges:
            endpoints = tuple(item for edge in edges for item in (edge.source_object, edge.target_object))
            selected = [node for node in projection.nodes if node.object in endpoints]
        top = {
            "nodes": [row.model_dump(mode="json") for row in selected],
            "edges": [row.model_dump(mode="json") for row in edges],
        }
        present_topology_versions(top, versions)
        project_topology_material(top)
        if top["nodes"] or top["edges"]:
            return top
    return None
