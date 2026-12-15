"""Page authorized, existing records without issuing any new delivery or observation."""

from hashlib import sha256
from json import dumps
from typing import Annotated, Literal

from pydantic import Field, StringConstraints

from anthill.contracts.base import StrictModel
from anthill.contracts.errors import PermissionDenied
from anthill.evidence.observations import ObservationRecord
from anthill.host.epochs import ContextEpochs
from anthill.host.history import material_delivered, read
from anthill.host.permissions import ReadPermissionPolicy
from anthill.reasoning.graph import EpistemicState


class RecallTarget(StrictModel):
    kind: Literal["cognition", "observation", "structure", "symptom", "interaction", "message"]
    ref: Annotated[str, StringConstraints(min_length=1, max_length=400)] = Field(
        description="Use message for a sent or received message_id (including REQUEST IDs), "
        "interaction for your own turn ID."
    )


class RecallContext(StrictModel):
    """Recall an authorized message, interaction, symptom, observation metadata, topology or
    judgment. Follow next_cursor for more. Unavailable references grant no access."""

    ref: Annotated[str, StringConstraints(min_length=1, max_length=400)] = Field(
        description=(
            "Message or request ID, own turn ID, symptom ID, observation ID or exact delivered "
            "version of a claim, hypothesis or topology item."
        ),
    )
    cursor: Annotated[str, StringConstraints(min_length=32, max_length=32)] | None = Field(
        None, description="Use next_cursor from the previous page for the same ref.",
    )


def actor_recall(tx, case_id, actor, selection, *, epochs, structure=None, message=None):
    """Project current actor-readable records; never replay native history or receipts."""
    ref = selection.ref
    case = tx.get(case_id)
    history = tx.history(case_id, actor)
    observations = {
        result["observation_id"] for _, actions in history for item in actions
        if isinstance(result := item.get("result"), dict) and "observation_id" in result
    }
    kinds = []
    if ref.startswith(("r:", "m:")) and message and message(ref):
        kinds.append("message")
    if ref.startswith(("claim:", "hyp:")) and ref in material_delivered(tx, case_id, actor):
        kinds.append("cognition")
    if structure and ref.startswith("topology:") and structure(ref):
        kinds.append("structure")
    if any(row.symptom_id == ref for row in case.task.goal.symptoms):
        kinds.append("symptom")
    if any(row.get("turn") == ref for row in read(tx, case_id, actor, kinds=("delivery", "response"))):
        kinds.append("interaction")
    if ref in observations:
        kinds.append("observation")
    if len(kinds) != 1:
        raise PermissionDenied("RECALL_UNAVAILABLE")
    target = RecallTarget(kind=kinds[0], ref=ref)
    if target.kind == "message":
        if selection.cursor is not None:
            raise PermissionDenied("RECALL_CURSOR_INVALID")
        # Persist only the locator. Project the authorized message again at wire time.
        return {"target": target.model_dump(mode="json"), "new_knowledge": False}

    rows = []

    def put(section, value):
        rows.append({"section": section, "value": value})

    def observation(oid):
        row = tx.observation(case_id, oid)
        if row is None or row.request is None or not row.matches_request(row.request):
            return
        ReadPermissionPolicy.for_task(case.task).check(case.task, row.request)
        if oid in observations:
            put("observations", observation_card(row, epochs, has_capture=False))

    if target.kind == "interaction":
        for delivery in read(tx, case_id, actor, kinds=("delivery",)):
            if delivery["turn"] == ref:
                for item in delivery["received"]:
                    if "message_id" in item and message and message(item["message_id"]):
                        put("interactions", {"turn": ref, "message_id": item["message_id"]})
        for _, actions in history:
            for item in actions:
                if item["turn"] == ref:
                    fields = ("turn", "name", "ordinal", "outcome", "reason_code",
                              "message_id", "request_id")
                    put("interactions", {key: item[key] for key in fields if key in item})
    elif target.kind == "observation":
        observation(ref)
    elif target.kind == "symptom":
        symptom = next((row for row in case.task.goal.symptoms if row.symptom_id == ref), None)
        if symptom:
            put("symptoms", symptom.model_dump(mode="json"))
            devices = {hint.casefold() for hint in symptom.object_hints}
            for row in tx.observations(case_id):
                if row.device.casefold() in devices:
                    observation(row.observation_id)
    elif target.kind == "structure" and structure is not None:
        if detail := structure(ref):
            put("structure", detail)
    elif target.kind == "cognition" and ref in material_delivered(tx, case_id, actor):
        canonical, _, version = ref.rpartition("@")
        if version.isdecimal() and len(version) < 12:
            events = tx.diagnosis_events(case_id)
            state = EpistemicState.from_events(case_id, events)
            # Delivery of the statement conveys no access to its cited observations.
            node = state.hypothesis_at(canonical,int(version)) or state.claim_at(canonical,int(version))
            if node:
                detail = node.model_dump(mode="json")
                if text := state.explanation(canonical,int(version)):
                    detail["rationale"] = text
                put("nodes", {"version_ref":ref, **detail})
    if not rows:
        raise PermissionDenied("RECALL_UNAVAILABLE")

    def cursor(offset):
        return sha256(dumps((case_id, actor, target.model_dump(), rows, offset),
                            sort_keys=True).encode()).hexdigest()[:32]

    offset = 0
    if selection.cursor is not None:
        issued = any(isinstance(result := item.get("result"), dict)
                     and result.get("next_cursor") == selection.cursor
                     for _, batch in history for item in batch if item["name"] == "recall_context")
        if issued:
            offset = next((i for i in range(1, len(rows)) if cursor(i) == selection.cursor), 0)
        if not offset:
            raise PermissionDenied("RECALL_CURSOR_INVALID")
    result, following = recall_page(target, rows, offset)
    if following is not None:
        result["next_cursor"] = cursor(following)
    return result


def observation_card(row: ObservationRecord, epochs: ContextEpochs, *, has_capture: bool) -> dict:
    ref = row.observation_id
    return {
        "observation_id": row.observation_id, "device": row.device,
        "operation": row.operation, "status": row.status.value,
        **({"cli_status": row.payload["cli_status"]} if "cli_status" in row.payload else {}),
        "collected_at": row.collected_at.isoformat() if row.collected_at else None,
        "epoch_match": "CURRENT" if row.matches_epochs(epochs) else "HISTORICAL_OR_UNKNOWN",
        **({"capture_ref": ref, "restore_with": "read_observation"}
           if has_capture
           else {}),
    }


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
