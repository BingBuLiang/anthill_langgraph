"""Project already-visible Scoping materials under the current selection limits."""

from collections import defaultdict, deque
from collections.abc import Callable, Collection, Sequence
from json import dumps, loads
from re import fullmatch

from anthill.agents.scoping.task_limits import scoping_task_limits
from anthill.communication.scoping import RESULT_RELATION_LIMIT
from anthill.evidence.epochs import EpochMatch
from anthill.workbench.views import ContextPack
from anthill.network.reads import READ_CLI
from anthill.host.scopes import InvestigationTarget
from anthill.host.scoping_records import ScopingGoal, ScopingResult
from anthill.topology.details import TopologyEdgeDetail
from anthill.network.cli_topology import source_locator
from anthill.topology.pool import TopologyPool
from anthill.topology.query import TopologySelection
from anthill.topology.versions import present_topology_versions
from anthill.workbench import working_set
from anthill.workbench.projection import (
    compact_schema, material_ranges, project_workbench, suppress_delivered_fact_duplicates,
)

_PARSER_UPDATE_EXAMPLES = 4


def scoping_focus(
    *, initial: bool, wide: bool, queried: set[str], acquired: set[str], writes: set[str],
) -> tuple[str, ...]:
    # In a bounded initial view explicit writes and queries precede parser bulk.
    refs = queried if initial else acquired
    if initial and not wide:
        refs = refs | writes
    return tuple(sorted(refs))


def scoping_model_input(
    context: ContextPack, *, basis: dict | None = None,
    devices: Collection[str] = (), targets: Collection[InvestigationTarget] = (),
    parent_targets: dict[str, list[dict]] | None = None,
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
    if parent_targets is not None:
        selectors = {
            operation: [row for row in rows if row["device"] in devices]
            for operation, rows in parent_targets.items() if operation != READ_CLI
        }
        selectors = {operation: rows for operation, rows in selectors.items() if rows}
    else:
        selectors = [
            target.model_dump(mode="json", exclude_defaults=True)
            for target in targets if target.device in devices
        ]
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


def project_scoping_windows(
    projected: list[dict], current: dict, *, entries: list[tuple[dict, dict, dict]],
    parser_disclosures: list[tuple[dict, dict]], access, initial: bool, terminal: bool,
    research_topology: bool, task_message: dict | None, remaining_resources: Callable[[], dict],
    project_payload: Callable[[dict], dict], fits: Callable[[object], bool],
) -> list[dict]:
    """Fit the existing projection to the actual wire; do not admit or dispatch tools."""
    current["context_pack"] = suppress_delivered_fact_duplicates(
        current["context_pack"], *(result for _, _, result in entries),
    )

    # A fresh catalog or window may be confirmed only after this send.
    # Show the existing counter when this exchange actually repeats material.
    include_connections = initial

    def encode(windows: list[dict]) -> list[dict]:
        view_topology = current["context_pack"].get("topology", {})
        if include_connections and (groups := device_connections(view_topology)):
            view_topology["device_connections"] = groups
        else:
            view_topology.pop("device_connections", None)
        if terminal:
            current["remaining_resources"] = remaining_resources()
        if windows:
            current["evidence_working_set"] = windows
        else:
            current.pop("evidence_working_set", None)
        for message, content, _ in entries:
            message["content"] = dumps(project_payload(content), ensure_ascii=False)
        for message, content in parser_disclosures:
            message["content"] = dumps(project_payload(content), ensure_ascii=False)
        projected[-1]["content"] = dumps(project_payload(current), ensure_ascii=False)
        return projected

    if include_connections and not fits(encode([])):
        include_connections = False
    if not fits(encode([])):
        # Discovery hints are optional; do not enlarge the model or raw-text budget.
        for _, content in parser_disclosures:
            content.pop("committed_parser_updates", None)
        slices = current["context_pack"].get("knowledge_slices", [])
        while slices and not fits(encode([])):
            slices.pop(0)  # Skill sessions project in LRU order.
    # The complete authorized rows are in relevance order. Only
    # give up rows under measured wire pressure, not a byte guess.
    # In particular, expanded background cannot starve an explicit
    # restore or a fresh tool delivery from this same response.
    graph = current["context_pack"].get("topology", {})
    originals = {k: tuple(graph.get(k, ())) for k in ("edges", "nodes")}
    omitted = {k: graph.get("omitted_" + k, 0) for k in originals}
    associations = tuple(graph.get("reference_associations", ()))
    omitted_associations = graph.get("omitted_reference_associations", 0)

    def show_associations(count):
        anchors = {edge["id"] for edge in graph.get("edges", ())}
        rows = [row for row in associations[:count] if row["report_ref"] in anchors]
        if rows:
            graph["reference_associations"] = rows
        else:
            graph.pop("reference_associations", None)
        count_omitted = omitted_associations + len(associations) - len(rows)
        if count_omitted:
            graph["omitted_reference_associations"] = count_omitted
        else:
            graph.pop("omitted_reference_associations", None)
    immediate = {(w.get("observation_id"), w.get("stream"), w.get("start_byte"))
                 for _, _, body in entries for w in body.get("windows", ())}

    def choose_graph(windows: list[dict]) -> bool:
        nonlocal include_connections
        if fits(encode(windows)):
            return True
        if include_connections:
            include_connections = False
            if fits(encode(windows)):
                return True
        if not research_topology or (windows and not any(
            (w.get("observation_id"), w.get("stream"), w.get("start_byte"))
            in immediate for w in windows
        )):
            # The new optional association view may not displace
            # otherwise fitting evidence in an ordinary bounded pass.
            shown = len(graph.get("reference_associations", ()))
            if shown:
                show_associations(0)
                if fits(encode(windows)):
                    return True
                show_associations(shown)
            return False
        before = {k: graph.get(k, []) for k in originals}
        def show(key, count):
            graph[key] = list(originals[key][:count])
            graph["omitted_" + key] = omitted[key] + len(originals[key]) - count
            if key == "edges":
                show_associations(len(associations))
        # Keep each edge as a whole (including typed endpoints).
        for key in ("nodes", "edges"):
            count = len(graph.get(key, ()))
            if not count:
                continue
            show(key, 0)
            if fits(encode(windows)):
                low, high = 0, count
                while low < high:
                    mid = (low + high + 1) // 2
                    show(key, mid)
                    if fits(encode(windows)):
                        low = mid
                    else:
                        high = mid - 1
                show(key, low)
                return True
        # Matching groups are optional views; they cannot block an
        # otherwise admissible request. Never send an orphan association.
        show_associations(0)
        if fits(encode(windows)):
            return True
        for key, rows in before.items():
            show(key, len(rows))
        show_associations(len(associations))
        return False

    if research_topology:
        choose_graph([])
    if access is None:
        return encode([])
    windows = working_set.select_working_set(
        access, [result for _, _, result in entries],
        fits=choose_graph, current_stdout_only=terminal,
    )
    if initial and not terminal and task_message is not None:
        question = loads(task_message["content"]).get("original_user_task")
        card = handoff_evidence_card(windows, question)
        if card:
            view = current["context_pack"]
            view["current_delivery_for_assigned_question"] = card
            rendered = encode(windows)
            if fits(rendered):
                return rendered
            # The optional card may not displace already-selected evidence.
            view.pop("current_delivery_for_assigned_question")
    return encode(windows)


def annotate_structural_source(
    actual: dict, basis_refs: Sequence[str], *, resolve_material: Callable[[dict], dict] | None,
    rendered_workbench: Callable[[], dict | None],
) -> None:
    # A raw capture locator has no citation authority.
    # Suggest only windows from that same observation
    # actually presented in this request; never substitute.
    if actual.get("code") == "STRUCTURAL_SOURCE_UNAVAILABLE" and (
        match := fullmatch(r"basis_refs\[(\d+)\]", str(actual.get("field_path")))
    ) and resolve_material and (
        rendered := rendered_workbench()
    ) is not None:
        wrong = basis_refs[int(match[1])]
        observation = (wrong[3:-8] if wrong.startswith("ev:obs:")
                       and wrong.endswith(":raw-cli") else wrong)
        if observation.startswith("obs:"):
            candidates = []
            for row in material_ranges(rendered):
                ref, citation = row.get("ref"), row.get("evidence_ref")
                if (not isinstance(ref, str)
                        or not isinstance(citation, str)
                        or not fullmatch(r"E[0-9]+", citation)
                        or row.get("stream") != "stdout"):
                    continue
                resolved = resolve_material({"observation_id": ref})
                if resolved["observation_id"] == observation:
                    candidates.append(citation)
            if candidates:
                shown = ", ".join(dict.fromkeys(candidates[:3]))
                actual["detail"] = (
                    "This observation lookup reference is not citable. For the same observation, "
                    f"choose the delivered window that covers your claim: {shown}."
                )
