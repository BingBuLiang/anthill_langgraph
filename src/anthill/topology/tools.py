"""Apply independent edits to a copy of the current topology."""

from anthill.topology.pool import AddEdge, RetractEdge, ReviseEdge
from anthill.topology.proposals import (
    CorrectTopology,
    RecordTopology,
    compile_correct_topology,
    compile_record_topology,
)
from anthill.topology.versions import topology_version


def apply_topology(original, action: RecordTopology | CorrectTopology, *, visible_graph, source):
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
                    "guidance": "Use a delivered material reference or restore the required observation span.",
                }]}
            ref = pin.partition("@")[0]
        refs.append(ref)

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
        try:
            result = graph.apply(op, visible=visible_graph(graph))
        except ValueError:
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
