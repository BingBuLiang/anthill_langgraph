"""Apply independent edits to a copy of the current topology."""

import logging
from sqlite3 import DatabaseError
from uuid import uuid4

from anthill.contracts.errors import DomainError
from anthill.evidence.anchors import observation_citation
from anthill.host.budget import BudgetResource, charge, reserve_tool
from anthill.host.grounding import received_content, require_content
from anthill.host.history import material_delivered
from anthill.host.policy import require_current_basis
from anthill.topology.feature_enrichment import merge_features
from anthill.topology.pool import (
    AddEdge,
    Query,
    RetractEdge,
    RetractNode,
    ReviseEdge,
    ReviseProperty,
    TargetUnavailable,
    UpsertNode,
)
from anthill.topology.proposals import (
    CorrectTopology,
    RecordTopology,
    compile_correct_topology,
    compile_record_topology,
)
from anthill.topology.query import inspect_topology, source_lookup
from anthill.topology.versions import topology_version


LIMITED_SOURCES = (
    "Use an authorized current delivered source if available. Without one, supported changes "
    "cannot be made. Only for unresolved structure use task:question with basis unresolved "
    "and explain the gap in note."
)


def limited_topology(bind, tx, case_id, actor, args):
    """Keep repair guidance aligned with the menu without changing source admission."""
    result = bind(tx, case_id, actor, args)
    for issue in result.get("errors", ()):
        if issue["code"] == "SOURCE_UNAVAILABLE":
            issue["guidance"] = LIMITED_SOURCES
    return result


def apply_topology(original, action: RecordTopology | CorrectTopology, *, visible_graph, source,
                   received):
    """Return a changed graph and item feedback. Invalid common sources reject the batch."""
    compile_proposal = (compile_record_topology if isinstance(action, RecordTopology)
                        else compile_correct_topology)
    refs = []
    for i, ref in enumerate(action.sources):
        if ref == "task:question":
            if action.basis != "unresolved" or not (action.note or "").strip():
                return None, {"status": "FAILED", "errors": [{
                    "path": "basis" if action.basis != "unresolved" else "note",
                    "code": "INVALID_TASK_SOURCE",
                    "guidance": "Use basis unresolved and describe the specific unknown in note when citing task:question.",
                }]}
        else:
            pin = source(ref)
            if not pin:
                return None, {"status": "FAILED", "errors": [{
                    "path": f"sources[{i}]", "code": "SOURCE_UNAVAILABLE",
                    "guidance": (
                        "Use a current authorized Evidence ID. For a raw observation or window, "
                        "call record_evidence with observation_id and supporting line_ranges, "
                        "then retry with the returned E ID instead of the window reference."
                    ),
                }]}
            ref = pin.partition("@")[0]
        refs.append(ref)

    publishes = (action.basis != "unresolved" if isinstance(action, RecordTopology)
                 else bool(action.replace_properties or action.replace_relation_properties))
    if publishes:
        require_content(received, (ref for ref in refs if ref.startswith("E")), "sources")

    graph = original.model_copy(update={"nodes": original.nodes.copy(), "edges": original.edges.copy()})
    errors, results = [], []
    changed = {"nodes": set(), "relations": set()}
    disclosed = False
    for item in compile_proposal(action, sources=list(dict.fromkeys(refs))):
        if item.error:
            error = item.error
            errors.append(error)
            results.append({"ok": False, **error})
            continue
        op = item.operation
        path = item.path
        if ((isinstance(op, UpsertNode) and "observed_features" in op.properties)
                or (isinstance(op, (ReviseProperty, RetractNode))
                    and op.property == "observed_features")):
            error = {"path": path, "code": "READ_ONLY_PROPERTY",
                     "guidance": "Omit observed_features. It comes from configuration reads."}
            errors.append(error)
            results.append({"ok": False, **error})
            continue
        visible = visible_graph(graph)
        try:
            result = graph.apply(op, visible=visible)
        except TargetUnavailable:
            result = {"ok": False, "code": "TARGET_UNAVAILABLE"}
        results.append({"path": path, **result})
        if result["ok"]:
            if result.get("changed"):
                group = ("relations" if isinstance(op, (AddEdge, ReviseEdge, RetractEdge))
                         else "nodes")
                changed[group].add(result["id"])
            continue
        code = result["code"]
        error = {"path": path, "code": code}
        if code == "MISSING_ENDPOINT":
            for field in ("source", "target"):
                endpoint = getattr(op, field)
                if endpoint in result["missing"]:
                    errors.append({
                        **error, "path": f"{path}.{field}",
                        "detail": f"{endpoint[:160]} is not recorded or available.",
                        "guidance": "Record the missing endpoint using supporting observations, "
                                    "or use an existing visible node ID. Retry only the failed relation.",
                    })
            continue
        if code == "NODE_TYPE_CONFLICT":
            disclosed = True
            error.update(path=f"{path}.type",
                         detail=f"{result['id'][:160]} already has type {result['existing_type'][:160]}.",
                         guidance="Reuse the existing type. Describe its role in properties, "
                                  "or use a distinct ID for a different object.")
        elif code == "ACTIVE_EDGES":
            disclosed = True
            error.update(relations=result["edges"],
                         guidance="Review the attached relations. Explicitly retract incorrect "
                                  "relations before retracting the node.")
        elif code == "DUPLICATE_EDGE":
            error["guidance"] = "Use the existing matching relation, or explicitly retract the incorrect one."
        else:
            if path.startswith("replace_properties") or path.startswith("retract_properties"):
                error["path"] = f"{path}.property"
            error["guidance"] = "Query current topology and use an available target and property. Retry only this item."
        errors.append(error)

    nodes, relations = len(changed["nodes"]), len(changed["relations"])
    if errors:
        status = "PARTIAL" if any(row["ok"] for row in results) else "FAILED"
    else:
        status = "UPDATED" if nodes or relations else "UNCHANGED"
    feedback = {"status": status, "nodes_changed": nodes, "relations_changed": relations,
                "_operations": results}
    if nodes or relations:
        feedback["_topology_transition"] = [
            topology_version(original.model_dump(mode="json")),
            topology_version(graph.model_dump(mode="json")),
        ]
    if errors:
        feedback["errors"] = errors
    elif status == "UNCHANGED":
        feedback["guidance"] = ("These discoveries are already recorded. Continue investigating "
                                "unresolved structure or hand off when ready.")
    if disclosed:
        feedback["_selection_version"] = topology_version(visible_graph(graph).citation_basis())
    return (graph if nodes or relations else None), feedback


TOPOLOGY_WRITE_EVENTS = frozenset({"record_topology", "correct_topology", "assert_structure"})


def structure_changed(result):
    rows = result.get("_operations", result.get("operations", ()))
    return any(row.get("ok") and row.get("changed") for row in rows)


def query_structure(tx, case_id, actor, query: Query, *, snapshot):
    selection = snapshot(tx, case_id)[1]
    charge(tx, case_id, BudgetResource.EVIDENCE_ACCESS)
    return {**inspect_topology(selection, query),
            "_selection_version": topology_version(selection.citation_basis())}


def update_topology(tx, case_id, actor, action: RecordTopology | CorrectTopology, *, epochs, allow_model_raw_output):
    require_current_basis(tx, case_id, actor, topology_chain=True)
    case = tx.get(case_id)
    authority = material_delivered(tx, case_id, actor)
    original = tx.topology(case_id)
    lookup, visible_graph = source_lookup(
        tx, case, epochs, allow_model_raw_output,
        lambda size: reserve_tool(tx, case_id, {BudgetResource.ARCHIVE_SCAN_BYTES: size},
                              f"structural:{uuid4().hex}", settle=True),
    )

    def source(ref):
        if ref.startswith("E"):
            return lookup(ref, explicit=True)
        if ref.startswith("O"):
            pin = observation_citation(
                tx, case_id, ref, authority, lambda candidate: lookup(candidate, explicit=True),
            )
        else:
            pin = lookup(ref, explicit=True) if ref in authority else None
        return pin if pin in authority else None

    try:
        graph, feedback = apply_topology(
            original, action, visible_graph=visible_graph, source=source,
            received=received_content(tx, case_id, actor),
        )
        if graph is not None:
            # Only publishing the graph copy is reversible, not archive I/O.
            with tx.savepoint():
                tx.replace_topology(original, graph)
            if (allow_model_raw_output and isinstance(action, RecordTopology)
                    and feedback["nodes_changed"]):
                published = graph
                for key, node in graph.nodes.items():
                    if key in original.nodes and not original.nodes[key].retracted:
                        continue
                    if (key.upper() not in case.task.readable_devices
                            or node.type.lower() == "interface"):
                        continue
                    try:
                        graph = merge_features(tx, graph, key.upper())
                    except Exception:
                        logging.exception("Configuration initialization failed for %s", key)
                if graph is not published:
                    feedback["_topology_transition"][1] = topology_version(
                        graph.model_dump(mode="json"),
                    )
        return feedback
    except (DomainError, DatabaseError):
        raise
    except Exception as error:
        # Dispatch logs the cause and records TOOL_ERROR in the same metered transaction.
        raise RuntimeError("Topology update failed") from error
