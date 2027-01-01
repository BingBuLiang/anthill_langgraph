"""Apply independent edits to a copy of the current topology."""

import logging
from sqlite3 import DatabaseError
from uuid import uuid4

from pydantic import ValidationError

from anthill.tools.feedback import FeedbackError, ToolFeedback

from anthill.contracts.errors import DomainError
from anthill.contracts.references import ReferenceIssue
from anthill.evidence.anchors import observation_citation
from anthill.evidence.sources import validation_sources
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
                   received, lookup=None):
    """Return a changed graph and item feedback. Invalid common sources reject the batch."""
    compile_proposal = (compile_record_topology if isinstance(action, RecordTopology)
                        else compile_correct_topology)
    refs = []
    for i, ref in enumerate(action.sources if isinstance(action, RecordTopology) else ()):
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

    publishes = isinstance(action, RecordTopology) and action.basis != "unresolved"
    if publishes:
        require_content(received, (ref for ref in refs if ref.startswith("E")), "sources",
                        lookup=lookup)

    items = (compile_proposal(action, sources=list(dict.fromkeys(refs)))
             if isinstance(action, RecordTopology) else compile_proposal(action))
    # Content admission is a batch precondition. Resolve item-local sources first,
    # without applying any changes, so unread evidence cannot publish a partial batch.
    bound_items = []
    for item in items:
        op = item.operation
        if not isinstance(action, CorrectTopology) or not isinstance(op, (ReviseProperty, ReviseEdge)):
            bound_items.append(item)
            continue
        bound = []
        source_error = None
        for i, ref in enumerate(op.sources):
            if ref == "task:question":
                if op.basis != "unresolved" or not (op.note or "").strip():
                    source_error = {"path": f"{item.path}.sources[{i}]", "code": "INVALID_TASK_SOURCE",
                                    "guidance": "Use unresolved basis and describe the gap in note."}
                    break
            else:
                pin = source(ref)
                if not pin:
                    source_error = {"path": f"{item.path}.sources[{i}]", "code": "SOURCE_UNAVAILABLE",
                                    "guidance": "Use a current authorized and delivered Evidence reference."}
                    break
                ref = pin.partition("@")[0]
            bound.append(ref)
        if source_error:
            bound_items.append(item._replace(operation=None, error=source_error))
            continue
        if op.basis != "unresolved":
            try:
                require_content(received, (ref for ref in bound if ref.startswith("E")),
                                f"{item.path}.sources", lookup=lookup)
            except ReferenceIssue as error:
                bound_items.append(item._replace(operation=None, error={
                    "path": f"{item.path}.sources", "code": "CONTENT_REQUIRED",
                    "guidance": error.guidance,
                }))
                continue
        bound_items.append(item._replace(operation=op.model_copy(update={"sources": list(dict.fromkeys(bound))})))

    graph = original.model_copy(update={"nodes": original.nodes.copy(), "edges": original.edges.copy()})
    errors, results = [], []
    changed = {"nodes": set(), "relations": set()}
    disclosed = False
    for item in bound_items:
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


class TopologyWriteFeedback(ToolFeedback):
    nodes: list[str] | None = None
    relations: list[str] | None = None


class _TopologyWriteTool:
    foldable = True
    resident_fields = ()

    def execute(self, arguments, context):
        try:
            action = self.input_model.model_validate(arguments)
        except ValidationError as exc:
            errors = []
            for issue in exc.errors(include_input=False, include_url=False):
                path = "".join(f"[{part}]" if isinstance(part, int) else
                               ("." if index else "") + str(part)
                               for index, part in enumerate(issue["loc"]))
                if not path and issue["type"] == "topology_empty_record":
                    path = "nodes"
                errors.append(FeedbackError(path=path or None, message=issue["msg"]))
            return TopologyWriteFeedback(status="FAILED", errors=errors), {}
        return context.topology.update(action, lambda result: self._feedback(action, result))

    def _feedback(self, action, result):
        status = result["status"]
        facts = {"topology_changed": structure_changed(result)}
        for key in ("topology_transition", "selection_version"):
            if f"_{key}" in result:
                facts[key] = result[f"_{key}"]
        fields = {}
        if status in {"UPDATED", "PARTIAL"}:
            nodes, relations = [], []
            for row in result.get("_operations", ()):
                if not row.get("ok") or not row.get("changed"):
                    continue
                group = relations if row["path"].startswith("relations[") else nodes
                if row["path"].startswith("corrections["):
                    index = int(row["path"].split("[", 1)[1].split("]", 1)[0])
                    group = relations if action.corrections[index].get("relation_id") is not None else nodes
                if row["id"] not in group:
                    group.append(row["id"])
            fields.update(nodes=nodes, relations=relations)
        if status == "UNCHANGED":
            fields["message"] = "提交的节点和关系均已记录，无新增信息。"
        if result.get("errors"):
            fields["errors"] = [FeedbackError(
                path=error.get("path"),
                message=" ".join(str(error[k]) for k in ("detail", "guidance") if error.get(k))
                        or "无法完成此项，请检查提交内容。",
            ) for error in result["errors"]]
        return TopologyWriteFeedback(status=status, **fields).wire(), facts


class RecordTopologyTool(_TopologyWriteTool):
    name = "record_topology"
    input_model = RecordTopology
    description = RecordTopology.__doc__


class CorrectTopologyTool(_TopologyWriteTool):
    name = "correct_topology"
    input_model = CorrectTopology
    description = (
        "纠正已登记的拓扑信息，不修改设备配置。每项从已有拓扑中复制 node_id 或 relation_id，二选一，省略另一项。\n"
        "replace_property：有依据确认新值时，替换单个属性，提供 property、value、sources 和 basis。\n"
        '{"corrections":[{"action":"replace_property","node_id":"N1","property":"mtu","value":1500,"sources":["E1"],"basis":"observed"}]}\n'
        "retract_property：只撤回不可靠的属性，保留节点或关系。\n"
        '{"corrections":[{"action":"retract_property","node_id":"N1","property":"mtu","reason":"原记录引用了其他接口的 MTU。"}]}\n'
        "retract：仅当整个节点或关系有误时撤回。\n"
        '{"corrections":[{"action":"retract","relation_id":"L1","reason":"邻居信息表明链路对端登记错误。"}]}\n'
        "返回 PARTIAL 时，成功项已保留，只重试失败项。"
    )


TOPOLOGY_WRITE_EVENTS = frozenset({"record_topology", "correct_topology", "assert_structure"})


def structure_changed(result):
    rows = result.get("_operations", result.get("operations", ()))
    return any(row.get("ok") and row.get("changed") for row in rows)


def query_structure(tx, case_id, actor, query: Query, *, snapshot):
    selection = snapshot(tx, case_id)[1]
    charge(tx, case_id, BudgetResource.EVIDENCE_ACCESS)
    return {**inspect_topology(selection, query),
            "_selection_version": topology_version(selection.citation_basis())}


def update_topology(tx, case_id, actor, action: RecordTopology | CorrectTopology, *,
                    allow_model_raw_output, feedback_factory=None):
    require_current_basis(tx, case_id, actor, topology_chain=True)
    case = tx.get(case_id)
    authority = material_delivered(tx, case_id, actor)
    original = tx.topology(case_id)
    lookup, visible_graph = source_lookup(
        tx, case, allow_model_raw_output,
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
            received=received_content(tx, case_id, actor), lookup=validation_sources(tx, case_id),
        )
        # Source scans and their charges precede this savepoint; graph publication,
        # feature side effects and feedback serialization succeed or roll back together.
        with tx.savepoint():
            if graph is not None:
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
            return feedback_factory(feedback) if feedback_factory else feedback
    except (DomainError, DatabaseError):
        raise
    except Exception as error:
        # Dispatch logs the cause and records TOOL_ERROR in the same metered transaction.
        raise RuntimeError("Topology update failed") from error
