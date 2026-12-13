"""Project already-visible Scoping materials under the current selection limits."""

from collections import defaultdict, deque
from collections.abc import Callable, Collection, Sequence
from re import fullmatch

from anthill.agents.scoping.task_limits import scoping_task_limits
from anthill.communication.scoping import RESULT_RELATION_LIMIT
from anthill.contracts.context_pack import ContextPack, EpochMatch
from anthill.contracts.scoping import ScopingGoal, ScopingResult, TopologyEdgeDetail
from anthill.network.cli_topology import source_locator
from anthill.topology.pool import TopologyPool
from anthill.topology.query import TopologySelection
from anthill.topology.versions import present_topology_versions
from anthill.workbench.projection import compact_schema, project_workbench

_PARSER_UPDATE_EXAMPLES = 4


def scoping_model_input(
    context: ContextPack, *, basis: dict | None = None, selectors: list | dict | None = None,
) -> dict:
    """Project only the materials and authorization needed by Scoping."""
    view = context.model_dump(
        mode="json", exclude_defaults=True,
        include={
            "diagnosis_goal": {"symptoms": True},
            "device_platforms": True, "device_capabilities": True,
            "task_constraints": {
                "excluded_fault_targets", "denied_read_devices",
                "denied_operations", "allowed_config_sections", "denied_config_sections",
            },
            "authorized_investigation": True,
            "topology": True,
            "evidence_summary": True, "observation_summary": True,
            "available_capabilities": True, "retained_spans": True,
            "skill_catalog": True, "knowledge_slices": True, "skill_feedback": True,
        },
    )
    if (feedback := view.get("skill_feedback")) and feedback.get("status") in {"REUSED", "LOADED"}:
        feedback["message"] = feedback["message"].partition("\n")[0]
    if limits := scoping_task_limits(context.question):
        view["user_constraints"] = list(limits)
    for operation in view.get("available_capabilities", []):
        if "parameters" in operation:
            operation["parameters"] = compact_schema(operation["parameters"], description_limit=120)
    for row in view.get("observation_summary", []):
        row.pop("epochs", None)
    view = project_workbench(view)
    if basis is not None:
        present_topology_versions(view.get("topology", {}), basis)
    if selectors:
        view.setdefault("authorized_investigation", {})["exact_read_selectors"] = selectors
    return view

def present_parser_updates(updates: dict, basis: dict, observation_id: str) -> dict:
    """Small discovery hints for real current updates, not a second topology view."""
    result = {}

    def derived_here(source: dict) -> bool:
        if source.get("origin") != "OBSERVATION_DERIVED":
            return False
        if observation_id in source.get("observation_refs", ()):
            # Edge query support resolves evidence IDs to authorized Observation roots.
            return True
        return any(
            ref in (observation_id, f"observation:{observation_id}")
            or ((locator := source_locator(ref)) is not None and locator[0] == observation_id)
            for ref in source.get("refs", source.get("material_refs", ()))
        )

    for group, mode, ref_field in (
        ("nodes", "GET_NODE", "node_ref"), ("edges", "GET_RELATION_DETAIL", "relation_ref"),
    ):
        if not (raw := updates.get(group)):
            continue
        samples = []
        for ref in raw["refs"]:
            if (row := basis.get(ref)) is None:
                continue
            kind = row.get("object", {}).get("object_type") if group == "nodes" else row.get("relation_type")
            if not isinstance(kind, str) or kind == "OPEN":
                continue
            fields = {
                field for field, sources in row.get("attribute_sources", {}).items()
                if fullmatch(r"[a-z][a-z0-9_]{0,47}", field) and any(derived_here(s) for s in sources)
            }
            if not fields and not any(derived_here(source) for source in row.get("sources", ())):
                continue
            samples.append({"id": ref, "category": kind, "fields": sorted(fields)[:_PARSER_UPDATE_EXAMPLES]})
        if samples:
            # Favor useful typed facts over generic anchors when the producer recorded both.
            samples.sort(key=lambda item: (item["category"] == "DEVICE", not item["fields"]))
            result[group] = {
                **({"count": raw["count"]} if len(samples) == len(raw["refs"]) else {}),
                "examples": samples[:_PARSER_UPDATE_EXAMPLES],
                "query": {"tool": "explore", "mode": mode, "ref_field": ref_field},
            }
    return result


def handoff_evidence_card(windows: Sequence[dict], question: str | None) -> dict | None:
    """Offer the existing handoff using only sources present in this request."""
    entries: dict[tuple[str, str], dict] = {}
    seen: set[str] = set()
    for row in windows:
        ref = row.get("evidence_ref")
        if (
            not isinstance(ref, str) or not ref or ref in seen
            or row.get("stream") != "stdout" or row.get("text_lossy")
            or row.get("epoch_match") != EpochMatch.MATCH.value
            or not row.get("text") or not row.get("device")
        ):
            continue
        seen.add(ref)
        device = row["device"]
        command = row.get("command") or row.get("operation") or ""
        entry = entries.setdefault((device, command), {"device": device, "source_refs": []})
        if command:
            entry["command"] = command
        entry["source_refs"].append(ref)
        if len(seen) == 6:
            break
    if not entries:
        return None
    return {
        "question": (
            question if question and len(question.encode("utf-8")) <= 768
            else "Use the original user task and its scope above."
        ),
        "delivered": list(entries.values()),
        "available_actions": (
            "If these references already answer the assigned question, use handoff now "
            "and distinguish configured declarations, captured state, and what the evidence "
            "cannot establish. No topology update has to succeed first. If the question remains "
            "materially unanswered and evidence is obtainable, use observe or look for that missing material."
        ),
    }


def device_connections(graph: dict) -> list[dict]:
    """Index a few visible connections by device, not a second set of graph facts."""
    relevant = {"ROUTE_NEXT_HOP", "PHYSICAL_LINK", "NEIGHBOR_REPORTED",
                "REFERENCE_BINDING", "REPORTED_CONNECTIVITY"}
    edges = {edge["id"]: edge for edge in graph.get("edges", ()) if edge["relation_type"] in relevant}
    devices: dict[str, dict] = {}

    def add(endpoint: dict, field: str, ref: str) -> None:
        device = endpoint.get("identity", {}).get("device")
        if not device or (device not in devices and len(devices) >= 4):
            return
        entry = devices.setdefault(device, {"device": device})
        refs = entry.setdefault(field, [])
        if len(refs) < 4 and ref not in refs:
            refs.append(ref)

    # Reserve slots for task-ranked unresolved pairs before indexing background.
    # A candidate target is not an endpoint of the recorded route relation.
    for row in graph.get("reference_associations", ()):
        if edge := edges.get(row["report_ref"]):
            add(edge["source_object"], "relation_refs", edge["id"])
            for match in row["matches"]:
                add(match["endpoint"], "candidate_for", edge["id"])
    for edge in edges.values():
        for endpoint in (edge["source_object"], edge["target_object"]):
            add(endpoint, "relation_refs", edge["id"])
    for node in graph.get("nodes", ()):
        obj = node["object"]
        if obj["object_type"] == "INTERFACE" and obj["identity"].get("device") in devices:
            add(obj, "interface_refs", node["id"])
    return list(devices.values())


def initial_handoff_refs(
    graph: TopologyPool,
    candidates: Collection[str],
    current: Collection[str],
    goal: ScopingGoal,
    footprint: Collection[str],
    committed: Collection[str],
    delivered: Collection[str],
    *, task_edges: tuple[TopologyEdgeDetail, ...] = (),
    focus_nodes: Collection[str] = (), research: bool = False,
) -> tuple[str, ...]:
    """Select complete relationship bundles from the current authorized projection."""
    nodes = graph.nodes.keys() & current
    edges = {
        ref: edge for ref, edge in graph.edges.items()
        if ref in candidates and ref in current and all(node in nodes for node in edge.node_refs)
    }
    anchors = {graph.node_id(obj) for obj in goal.known_objects} & nodes
    seed_devices = set(goal.boundary_devices)
    focus = set(footprint)
    devices = {ref: graph.nodes[ref].object.identity.get("device") for ref in nodes}

    # This is distance in the accepted relationship set for selection priority,
    # not adjacency, forwarding, or a claim that a path exists.
    neighbors: dict[str, set[str]] = defaultdict(set)
    for edge in edges.values():
        if isinstance(edge.target, str):
            neighbors[edge.source].add(edge.target)
            neighbors[edge.target].add(edge.source)
    distance = dict.fromkeys(
        (ref for ref, device in devices.items() if device in seed_devices or ref in anchors), 0,
    )
    queue = deque(distance)
    while queue:
        ref = queue.popleft()
        for next_ref in neighbors[ref]:
            if next_ref not in distance:
                distance[next_ref] = distance[ref] + 1
                queue.append(next_ref)

    selected: dict[str, None] = {}

    def take(bundle: tuple[str, ...]) -> None:
        missing = tuple(ref for ref in dict.fromkeys(bundle) if ref not in selected)
        if research or len(selected) + len(missing) <= RESULT_RELATION_LIMIT:
            selected.update(dict.fromkeys(missing))

    # Use the same current, task-relative rows as the Workbench. A reported
    # target needs no fictional canonical owner. A resolved interpretation
    # also carries its present binding(s) and their real endpoint identities.
    for detail in task_edges:
        ref = detail.id
        if ref not in edges:
            continue
        related = tuple(dict.fromkeys((ref, *detail.binding_refs, *((detail.resolves,) if detail.resolves else ()))))
        if any(key not in current or key not in graph.edges
               or any(node not in nodes for node in graph.edges[key].node_refs) for key in related):
            continue
        take(tuple(value for key in related for value in (key, *graph.edges[key].node_refs)))
    if research:
        for ref in sorted((anchors | set(focus_nodes) | set(committed)) & nodes & candidates,
                          key=graph.semantic_key):
            take((ref,))
        return tuple(selected)

    def edge_rank(ref: str) -> tuple:
        edge = edges[ref]
        return (
            min(distance.get(node, len(nodes)) for node in edge.node_refs),
            all(devices[node] not in focus for node in edge.node_refs),
            ref not in committed,
            ref not in delivered,
            graph.semantic_key(ref),
        )

    pertinent = (
        ref for ref, edge in edges.items()
        if any(
            node in distance or devices[node] in focus for node in edge.node_refs
        )
    )
    for ref in sorted(pertinent, key=edge_rank):
        edge = edges[ref]
        take((ref, *edge.node_refs))
    for ref in sorted(nodes.intersection(candidates),
                      key=lambda ref: (ref not in anchors, devices[ref] not in seed_devices,
                                       devices[ref] not in focus, graph.semantic_key(ref))):
        take((ref,))
    return tuple(selected)


def projected_handoff(
    handoff: ScopingResult, *, result: ContextPack, projection: TopologySelection,
    topology: TopologyPool, has_capture: Callable[[str], bool],
) -> ScopingResult:
    """Keep only current, authorized handoff sources retained in the recipient view."""
    handoff_refs = set(handoff.topology_refs) & projection.citation_basis().keys()
    # Retain an Initial handoff bundle only while this receiver's current
    # projection authorizes the relationship and both selected endpoints.
    for ref in tuple(handoff_refs):
        if (edge := topology.edges.get(ref)) is not None and (
            any(node not in handoff_refs for node in edge.node_refs)
        ):
            handoff_refs.remove(ref)
    return handoff.model_copy(
        update={
            "topology_refs": tuple(
                ref for ref in handoff.topology_refs
                if ref in handoff_refs
            ),
            "observation_refs": tuple(
                row.observation_id
                for row in result.observation_summary
                if row.observation_id in handoff.observation_refs
            ),
            "scoping_raw_coverage": tuple(
                coverage for coverage in handoff.scoping_raw_coverage
                if any(
                    row.observation_id == coverage.observation_id
                    and row.epochs == result.target_epochs
                    for row in result.observation_summary
                )
                and has_capture(coverage.observation_id)
            ),
            "evidence_refs": tuple(
                row.evidence_id
                for row in result.evidence_summary
                if row.evidence_id in handoff.evidence_refs
                and row.active
                and row.epoch_match is EpochMatch.MATCH
            ),
            "span_refs": tuple(
                ref
                for ref in handoff.span_refs
                if any(row.span_id == ref for row in result.retained_spans)
            ),
        }
    )
