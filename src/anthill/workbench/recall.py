"""Page authorized, existing records without issuing any new delivery or observation."""

from collections.abc import Callable, Iterable, Mapping
from json import dumps

from anthill.contracts.case import DiagnosisGoal
from anthill.contracts.context_pack import ContextEpochs
from anthill.contracts.evidence_access import RecallTarget
from anthill.contracts.observations import ObservationRecord
from anthill.reasoning.versions import canonical_ref
from anthill.topology.inspection import recalled_structure
from anthill.topology.query import TopologySelection
from anthill.topology.versions import topology_ref
from anthill.workbench.history_projection import recalled_interaction


def observation_card(row: ObservationRecord, epochs: ContextEpochs, *, has_capture: bool) -> dict:
    ref = row.observation_id
    return {
        "observation_id": row.observation_id, "device": row.device,
        "operation": row.operation, "status": row.status.value,
        "collected_at": row.collected_at.isoformat() if row.collected_at else None,
        "epoch_match": "CURRENT" if all(
            row.payload.get(key) == value for key, value in epochs.model_dump().items()
        ) else "HISTORICAL",
        **({"capture_ref": ref, "restore_with": "look.restore"}
           if has_capture
           else {}),
    }


def put_relations(
    canonical: str, graph: dict, permitted: dict[str, dict], put: Callable[[str, dict], None],
) -> None:
    put("nodes", permitted[canonical])
    # A graph page keeps each selected relationship's endpoints with that
    # relationship. The omitted tail must not sit behind all evidence stubs.
    for relation in graph["relations"]:
        source, target = relation["source"]["ref"], relation["target"]["ref"]
        if target in permitted and (source in permitted or topology_ref(source)):
            put("relation_group", {
                "relation": relation,
                "nodes": [permitted[key] for key in (source, target) if key in permitted],
            })


def recall_rows(
    target: RecallTarget, *, goal: DiagnosisGoal, observations: Mapping[str, ObservationRecord],
    observation: Callable[[str], dict | None], relations: Callable[[], TopologySelection],
    cognition: Callable[[str, Callable], None],
    interactions: Callable[[str | None], Iterable[tuple[str, tuple[dict, ...]]]],
    history_arguments: Callable,
) -> list[dict]:
    ref = target.ref
    selectors = {ref, canonical_ref(ref)}
    rows = []

    def put(section: str, value: dict) -> None:
        rows.append({"section": section, "value": value})

    if target.kind == "observation":
        if observed := observation(ref):
            put("observations", observed)
    elif target.kind == "symptom":
        symptom = next((row for row in goal.symptoms if row.symptom_id == ref), None)
        if symptom:
            put("symptoms", symptom.model_dump(mode="json"))
            hints = {item.casefold() for item in symptom.object_hints}
            for row in observations.values():
                if row.device.casefold() in hints and (observed := observation(row.observation_id)):
                    put("observations", observed)
                    selectors.update((row.observation_id, row.device))
    elif target.kind == "structure":
        if top := recalled_structure(relations(), ref):
            put("structure", top)
            for item in (*top["nodes"], *top["edges"]):
                selectors.update(item.get("source_captures", ()))
    elif target.kind == "cognition":
        cognition(target.ref, put)
    if rows or target.kind == "interaction":
        invocation = ref if target.kind == "interaction" else None
        for source, messages in interactions(invocation):
            interaction = recalled_interaction(
                messages, source, explicit=invocation is not None,
                selectors=None if invocation else selectors, history_arguments=history_arguments,
            )
            if interaction is not None:
                put("interactions", interaction)
    return rows


def recall_page(target: RecallTarget, rows: list[dict], offset: int) -> tuple[dict, int | None]:
    """Render the existing bounded recall page without granting a continuation."""
    selected = []
    page_bytes = 0
    for source in rows[offset:offset + 8]:
        row = source
        size = len(dumps(row, ensure_ascii=False).encode())
        if size > 12000:
            row = {"section": "gap", "value": {"code": "RECALL_ITEM_EXCEEDS_PAGE"}}
            size = len(dumps(row).encode())
        if page_bytes + size > 12000:
            break
        selected.append(row)
        page_bytes += size

    result = {"target": target.model_dump(mode="json"), "new_knowledge": False}
    for row in selected:
        section, value = row["section"], row["value"]
        if section in {"nodes", "relation_group"}:
            graph = result.setdefault("cognition_graph", {"nodes": [], "relations": []})
            nodes = [value] if section == "nodes" else value["nodes"]
            if section == "relation_group":
                graph["relations"].append(value["relation"])
            for node in nodes:
                if node not in graph["nodes"]:
                    graph["nodes"].append(node)
        else:
            result.setdefault(section, []).append(value)
    end = offset + len(selected)
    return result, end if end < len(rows) else None
