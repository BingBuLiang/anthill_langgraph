"""Page authorized, existing records without issuing any new delivery or observation."""

from hashlib import sha256
from json import dumps
from typing import Annotated, Literal

from pydantic import Field, StringConstraints

from anthill.case.records import current_epochs
from anthill.contracts.base import StrictModel
from anthill.contracts.errors import PermissionDenied
from anthill.evidence.observations import ContextEpochs, ObservationRecord
from anthill.host.history import material_delivered
from anthill.host.policy import ReadPermissionPolicy
from anthill.reasoning.graph import statement_at


class RecallTarget(StrictModel):
    kind: Literal["cognition", "observation", "structure", "symptom", "interaction", "message"]
    ref: Annotated[str, StringConstraints(min_length=1, max_length=400)] = Field(
        description="Use message for a sent or received message_id (including REQUEST IDs), "
        "interaction for your own turn ID."
    )


def turn_refs(tx, case_id, actor):
    """Number this instance's completed replies in journal order, independent of folding."""
    turns = (row["turn"] for _, row in tx.actor_events(case_id, actor, kinds=("response",))
             if tx.turn(case_id, row["turn"])[2])
    return {turn: f"T{i}" for i, turn in enumerate(turns, 1)}


def actor_recall(tx, case_id, actor, selection, *, structure=None, message=None, interaction=None):
    """Project current actor-readable records; never replay native history or receipts."""
    ref = selection.ref
    case = tx.get(case_id)
    history = tx.history(case_id, actor)
    observations = {
        result["observation_id"] for _, actions in history for item in actions
        if isinstance(result := item.get("result"), dict) and "observation_id" in result
    }
    kinds = []
    if ref.startswith(("Q", "m:")) and message and message(ref):
        kinds.append("message")
    if ref.startswith(("claim:", "hyp:")) and ref in material_delivered(tx, case_id, actor):
        kinds.append("cognition")
    if structure and structure(ref):
        kinds.append("structure")
    if any(row.symptom_id == ref for row in case.task.goal.symptoms):
        kinds.append("symptom")
    if interaction and ref.startswith("T") and ref[1:].isdecimal():
        ref = next((turn for turn, short in turn_refs(tx, case_id, actor).items()
                    if short == ref), ref)
    if interaction and (ref == "history" or ref.startswith("historical:") or any(
        row.get("turn") == ref
        for _, row in tx.actor_events(case_id, actor, kinds=("delivery", "response"))
    )):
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
            put("observations", observation_card(row, current_epochs(tx, case_id)))

    if target.kind == "interaction":
        rows = interaction(ref)
        if not rows:
            raise PermissionDenied("RECALL_UNAVAILABLE")
        count = len(rows)
        offset = 0
        if selection.cursor is not None:
            issued = next((r for _, batch in reversed(history) for action in batch
                           if action["name"] == "recall_context"
                           and isinstance(r := action.get("result"), dict)
                           and r.get("next_cursor") == selection.cursor
                           and r.get("target") == target.model_dump()), None)
            if not issued:
                raise PermissionDenied("RECALL_CURSOR_INVALID")
            offset = issued["_next_offset"]
            count = issued["_interaction_page"][2]
        pages = _interaction_rows(rows[:count])
        if selection.cursor and _page_key(case_id, actor, ref, pages, offset) != selection.cursor:
            raise PermissionDenied("RECALL_CURSOR_INVALID")
        # Store only the locator. The wire must revalidate even a previously accepted page.
        _, following = recall_page(target, pages, offset)
        result = {"target": target.model_dump(), "new_knowledge": False,
                  "_interaction_page": [offset, _page_key(case_id, actor, ref, pages, offset), count]}
        if following is not None:
            result.update(next_cursor=_page_key(case_id, actor, ref, pages, following),
                          _next_offset=following)
        return result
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
        if statement := statement_at(tx, case_id, actor, ref):
            node, rationale, _ = statement
            detail = node.model_dump(mode="json")
            if rationale:
                detail["rationale"] = rationale
            put("nodes", {"version_ref": ref, **detail})
    if not rows:
        raise PermissionDenied("RECALL_UNAVAILABLE")

    rows = _bounded_rows(rows)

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
    end = following or len(rows)
    result.update(item_range=[offset, end], remaining=len(rows) - end)
    if following is not None:
        result["next_cursor"] = cursor(following)
    return result


def observation_card(row: ObservationRecord, epochs: ContextEpochs) -> dict:
    return {
        "observation_id": row.observation_id, "device": row.device,
        "operation": row.operation, "status": row.status.value,
        **({"cli_status": row.payload["cli_status"]} if "cli_status" in row.payload else {}),
        "collected_at": row.collected_at.isoformat() if row.collected_at else None,
        "epoch_match": "CURRENT" if row.matches_epochs(epochs) else "HISTORICAL_OR_UNKNOWN",
    }


def recall_page(target: RecallTarget, rows: list[dict], offset: int) -> tuple[dict, int | None]:
    """Render the existing bounded recall page without granting a continuation."""
    selected = []
    page_bytes = 0
    for row in rows[offset:offset + 8]:
        measured = row.get("_largest", {"section": row["section"], "value": row["value"]})
        size = len(dumps(measured, ensure_ascii=False).encode())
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


def _stable_interaction(row, *, largest=False):
    if row.get("name") != "recall_context" or not isinstance(row.get("result"), dict):
        return row
    result = row["result"]
    if "observations" in result:
        result = {
            **result,
            "observations": [
                {**card, "epoch_match": "HISTORICAL_OR_UNKNOWN"}
                if largest
                else {k: v for k, v in card.items() if k != "epoch_match"}
                for card in result["observations"]
            ],
        }
    for section in ("actions", "interactions"):
        if section in result:
            result = {**result, section: [
                _stable_interaction(item, largest=largest) for item in result[section]
            ]}
    return {**row, "result": result}


def _page_key(case_id, actor, ref, rows, offset):
    # Bind immutable values before fragmentation, including all assistant arguments.
    bound = [entry.get("_binding", entry) for entry in rows]
    return sha256(dumps([case_id, actor, ref, bound, offset], sort_keys=True).encode()).hexdigest()[
        :32
    ]


def _bounded_rows(rows):
    pages = []
    for i, entry in enumerate(rows):
        if len(dumps(entry.get("_largest", entry), ensure_ascii=False).encode()) <= 12000:
            pages.append(entry)
            continue
        row = entry["value"]
        encoded = dumps(row, ensure_ascii=False)
        section = entry["section"]
        if "_binding" in entry:
            # JSON whitespace keeps offsets fixed across applicability changes.
            current = '"epoch_match": "CURRENT"'
            encoded = encoded.replace(
                current, current.ljust(len('"epoch_match": "HISTORICAL_OR_UNKNOWN"'))
            )
        identity = {} if section == "interactions" else {"section": section}
        for start in range(0, len(encoded), 1600):
            pages.append(
                {
                    "section": "interactions" if section == "interactions" else "fragments",
                    "value": {
                        **identity,
                        "item": i,
                        "offset": start,
                        "length": len(encoded),
                        "json_fragment": encoded[start : start + 1600],
                    },
                }
            )
            if "_binding" in entry:
                pages[-1]["_binding"] = [i, start, entry["_binding"] if not start else None]
    return pages


def _interaction_rows(rows):
    entries = []
    for row in rows:
        entry = {"section": "interactions", "value": row}
        stable = _stable_interaction(row)
        if stable != row:
            entry["_binding"] = {"section": "interactions", "value": stable}
            entry["_largest"] = {
                "section": "interactions",
                "value": _stable_interaction(row, largest=True),
            }
        entries.append(entry)
    return _bounded_rows(entries)


def interaction_page(case_id, actor, ref, rows, locator, *, short_ref=None):
    offset, digest, count = locator
    pages = _interaction_rows(rows[:count])
    if digest != _page_key(case_id, actor, ref, pages, offset):
        return None
    page, following = recall_page(RecallTarget(kind="interaction", ref=ref), pages, offset)
    end = following or len(pages)
    page["remaining"] = len(pages) - end
    if ref == "history" or short_ref:
        del page["target"]
        page["ref"] = short_ref or ref
        page["history" if ref == "history" else "actions"] = page.pop("interactions", [])
    else:
        page["item_range"] = [offset, end]
    if following is not None:
        page["next_cursor"] = _page_key(case_id, actor, ref, pages, following)
    return page
