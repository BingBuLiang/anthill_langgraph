"""Project existing tool and message history under current delivery permissions."""

from hashlib import sha256
from json import dumps

from pydantic import ValidationError

from anthill.contracts.errors import DomainError, PermissionDenied
from anthill.evidence.observations import OBSERVATION_READ_ACTIONS, OBSERVATION_SEARCH_ACTIONS
from anthill.evidence.search import search_locator_current
from anthill.evidence.sources import inspection_visible, source_is_current, verified_restore
from anthill.host.history import COGNITION_WRITE_EVENTS, material_delivered, source_only_refs
from anthill.host.policy import cli_allowed
from anthill.knowledge.tools import SkillLoadProposal, skill_identity
from anthill.topology.versions import topology_id, topology_rows, topology_version

_RAW_ACTIONS = OBSERVATION_READ_ACTIONS | {"read_cli", "inspect_evidence"}


def _line_hint(line):
    """Keep both the keyword and trailing value without duplicating the complete line."""
    line = line.strip()
    if len(line) < 2:
        return line
    middle = len(line) // 2
    return line[:min(middle, 12)] + "…" + line[max(middle, len(line) - 8):]


def history_hooks(*, authorize, resolve, material, catalog, allow_text):
    """Bind message recall and history rendering to the same disclosure rules."""
    def cli_denial(event):
        if event["name"] == "read_cli":
            return next((detail for detail in event.get("detail", ())
                         if isinstance(detail, dict) and detail.get("stage") == "HOST_ADMISSION"
                         and "allowed_commands" in detail), None)
        return None

    def historical_message(tx, case_id, actor, message):
        if message["receiver"] == actor:
            if not authorize(tx, case_id, actor, "receive", message["sender"]):
                return None
        elif message["sender"] != actor:
            return None

        def pin(ref):
            # A citation can remain visible without delivery of the underlying evidence.
            if ref.startswith("E"):
                return material(tx, case_id, ref)
            return resolve(tx, case_id, actor, ref)

        visible = project_message(tx, case_id, message, pin, resolve)
        if any(ref.startswith("E") for ref in visible.get("references", ())):
            received = material_delivered(tx, case_id, actor)
            if indirect := source_only_refs(visible["references"], received):
                visible["source_only_refs"] = indirect
        return visible

    def recalled_message(tx, case_id, actor, ref):
        for event in read(tx, case_id, actor, kinds=("sent", "closed", "delivery")):
            for message in event.get("received", ()):
                if message.get("message_id") == ref:
                    return historical_message(tx, case_id, actor, message)
            if event.get("message_id") == ref and event["message"]["sender"] == actor:
                return historical_message(tx, case_id, actor, event["message"])
        return None

    def message_target(event):
        if event["name"] == "recall_context" and "result" in event:
            target = event["result"]["target"]
            if target["kind"] == "message":
                return target["ref"]
        return None

    def project_history(tx, case_id, actor, history, structure, *, pressure=False):
        from anthill.host.tools import tool_result

        messages, replayed, refs = [], {}, set()
        latest = {(event["turn"], event["ordinal"]) for _, batch in history[-1:] for event in batch}
        # Only complete bodies emitted into this very request justify a shorter result.
        visible_bodies = {}
        visible_reports = {}
        actions = {(e["turn"], e["ordinal"]): e for _, batch in history for e in batch}
        # A selection closes earlier windows of this actor only. Reads in the same
        # model response have not yet been shown, so they start a new visibility period.
        retained, selected, newest = {}, set(), set()
        for _, batch in history:
            for event in batch:
                if event["name"] != "record_evidence" or event["outcome"] != "EXECUTED":
                    continue
                result = event["result"]
                oid = result["observation_id"]
                retained = {pin: key for pin, key in retained.items()
                            if not pin.startswith(f"window:{oid}:")}
                selected.update(result["evidence_refs"])
                if (event["turn"], event["ordinal"]) in latest:
                    newest.update(result["evidence_refs"])
            for event in batch:
                result = event.get("result")
                if (event["name"] in _RAW_ACTIONS and isinstance(result, dict)
                        and "text" in result and result.get("material_ref")):
                    retained[result["material_ref"]] = event["turn"], event["ordinal"]
        if pressure:
            # Preserve the latest reads, including repeats pointing at an older body.
            retained = {
                pin: retained[pin] for key in latest
                if isinstance(result := actions[key].get("result"), dict)
                and (pin := result.get("material_ref")) in retained
            }
        windows = [
            actions[key]["result"] for pin, key in retained.items()
            if pin.startswith("window:") and _feedback_current(
                actions[key], material, tx, case_id, structure, actor, allow_text)
        ]
        locators = set()
        received_messages = []
        for entry in read(tx, case_id, actor, kinds=("delivery", "response")):
            if entry["kind"] == "delivery":
                received = []
                for item in entry["received"]:
                    if "message_id" not in item:
                        received.append({"system": item})
                    elif visible := historical_message(tx, case_id, actor, item):
                        received.append({"message": message_view(visible)})
                        received_messages.append(visible)
                        if visible.get("verdict"):
                            visible_reports[visible["message_id"]] = visible
                if received:
                    content = dumps({"historical_events": received}, ensure_ascii=False)
                    messages.append({"role": "user", "content": content})
                continue
            if not entry["finished"]:
                continue
            reply = entry["message"]
            calls = reply.get("tool_calls", ())
            if not calls and not reply.get("content"):
                continue
            messages.append(reply)
            for ordinal, call in enumerate(calls):
                event = actions.get((entry["turn"], ordinal))
                if event is None:
                    value = {"status": "HISTORICAL_OUTCOME_UNAVAILABLE"}
                else:
                    key = entry["turn"], ordinal
                    raw = event["name"] in _RAW_ACTIONS
                    result = event.get("result")
                    has_body = raw and isinstance(result, dict) and "text" in result and "material_ref" in result
                    safe = _feedback_current(event, material, tx, case_id, structure, actor, allow_text)
                    if event["name"] == "list_commands" and "result" in event:
                        row = event["result"]
                        try:
                            safe = set(row["commands"]) <= set(catalog(tx, case_id, actor, row["device"]))
                        except DomainError:
                            safe = False
                    if issue := cli_denial(event):
                        task = tx.get(case_id).task
                        device = issue["device"]
                        safe = safe and (device in task.readable_devices) and (
                            cli_allowed(task)
                        )
                        if safe and issue["allowed_commands"]:
                            try:
                                safe = set(issue["allowed_commands"]) <= set(catalog(tx, case_id, actor, device))
                            except DomainError:
                                safe = False
                    value = _project_feedback(event) if safe else {"status": "HISTORICAL_SOURCE_UNAVAILABLE"}
                    if safe and event["name"] == "load_skill" and "result" in value:
                        value = {**value, "result": _project_skill_result(
                            value["result"], call, visible_bodies, event["turn"], ordinal,
                        )}
                    if safe and (ref := message_target(event)):
                        msg = recalled_message(tx, case_id, actor, ref)
                        if msg is None:
                            value = {"status": "HISTORICAL_SOURCE_UNAVAILABLE"}
                        elif visible_reports.get(ref) == msg:
                            value = {**value, "result": {**value["result"], "in_historical_events": True}}
                        else:
                            value = {**value, "result": {**value["result"], "messages": [message_view(msg)]}}
                    if (safe and result and isinstance(result, dict) and key not in latest
                            and result.get("status") == "HISTORICAL_ONLY"):
                        del value["result"]["text"]
                    if safe and has_body and retained.get(result["material_ref"]) == key:
                        pin = result["material_ref"]
                        refs.add(pin)
                        if pin.startswith("E") and any(
                            w["observation_id"] == result["observation_id"]
                            and w["start_byte"] <= result["start_byte"]
                            and w["end_byte"] >= result["end_byte"] for w in windows
                        ):
                            del value["result"]["text"]
                            value["result"]["text_in_observation"] = True
                    elif safe and has_body:
                        # Strip only after checking the exact archive, version and coordinates.
                        del value["result"]["text"]
                        value["result"].pop("raw_delivery", None)
                        if result["material_ref"].startswith("E"):
                            locators.add(result["material_ref"])
                            value["result"]["inspect_evidence"] = {"ref": result["material_ref"]}
                        else:
                            row = tx.observation(case_id, result["observation_id"])
                            value["result"].update(device=row.device, command=row.request.command)
                            value["result"]["restore"] = {
                                "observation": result["observation_id"],
                                "byte_range": [result["start_byte"], result["end_byte"]],
                            }
                    if (safe and raw and "text" in value.get("result", {})
                            and result.get("material_ref", "").startswith("window:")):
                        # Number short locators separately so the archived text remains byte-exact.
                        lines = result["text"].removesuffix("\n").split("\n")
                        if len(lines) > 1:
                            value["result"]["line_hints"] = {
                                str(i): _line_hint(line)
                                for i, line in enumerate(lines, result["lines_read"][0])
                            }
                    if safe and key in latest:
                        replayed[key] = call["id"]
                messages.append(tool_result(call["id"], {
                    key: val for key, val in value.items()
                    if key not in {"actor", "kind", "ordinal", "turn"}
                }))
        topology_pins = {ref: f"{ref}@{topology_version(basis)}" for ref, basis in structure.items()}
        feedback = []
        for _, events in history[-1:]:
            for row in events:
                if cli_denial(row) and (row["turn"], row["ordinal"]) not in replayed:
                    continue  # Its historical command catalog is no longer authorized.
                if _feedback_current(row, material, tx, case_id, structure, actor, allow_text):
                    feedback.append(_project_feedback(row))
                elif row["name"] in OBSERVATION_READ_ACTIONS | {"read_cli"}:
                    feedback.append({**row, "result": {"status": "ARCHIVE_SOURCE_UNAVAILABLE",
                        "guidance": "The previous result cannot be safely delivered; obtain current evidence."}})
        for event in feedback:
            if event["name"] == "list_commands" and isinstance(result := event.get("result"), dict):
                allowed = catalog(tx, case_id, actor, result["device"])
                if not set(result["commands"]).issubset(allowed):
                    raise PermissionDenied("REPLAY_CATALOG_AUTHORITY_CHANGED")
        index = []
        for event in feedback:
            call_id = replayed.get((event["turn"], event["ordinal"]))
            if call_id is None:
                index.append(event)
                continue
            # Surface no-change outcomes immediately, without copying the tool payload.
            receipt = {
                "turn": event["turn"], "ordinal": event["ordinal"], "name": event["name"],
                "native_tool_call_id": call_id,
            }
            result = event.get("result")
            if isinstance(result, dict):
                status = result.get("status")
                if result.get("raw_delivery") == "ALREADY_VISIBLE":
                    status = "ALREADY_VISIBLE"
                if status in {"ALREADY_VISIBLE", "ALL_OBSERVATION_TEXT_DELIVERED",
                              "REUSED_QUERY", "UNCHANGED"}:
                    receipt["status"] = status
            if event["outcome"] == "REJECTED":
                receipt["reason_code"] = event.get("reason_code", "REJECTED")
            index.append(receipt)
        for event in feedback:
            result = event.get("result")
            if isinstance(result, dict) and "material_ref" in result:
                if not result["material_ref"].startswith(("window:", "E")):
                    refs.add(result["material_ref"])
            if event["name"] == "query_topology" and isinstance(result, dict):
                refs.update(topology_pins[key] for key in topology_rows(result) if key in topology_pins)
            if event["name"] in COGNITION_WRITE_EVENTS and isinstance(result, dict):
                refs.update(pin for key in ("claims", "hypotheses") for pin in result.get(key, ()))
        output = {"native_history": messages, "feedback": index}
        if visible_bodies:
            output["_visible_skills"] = [list(key) for key in visible_bodies]
            output["loaded_skills"] = [
                {"skill_id": skill, "section_id": section, "skill_version": version,
                 **({"reference_version": ref} if ref else {})}
                for skill, section, version, ref, _ in visible_bodies
            ]
        output["_selected"] = selected
        output["_newest"] = newest
        output["_locators"] = locators
        return output, refs, received_messages

    return project_history, recalled_message


def _feedback_current(event, material, tx, case_id, structure, actor, allow_text):
    result = event.get("result")
    if not isinstance(result, dict):
        return True
    if event["name"] == "search_evidence":
        return allow_text and all(material(tx, case_id, m["ref"]) == m["ref"]
                                  for m in result["matches"])
    if event["name"] == "record_evidence":
        return allow_text and all(material(tx, case_id, p) == p for p in result["evidence_refs"])
    if event["name"] == "inspect_evidence":
        if result.get("status") == "HISTORICAL_ONLY":
            return inspection_visible(tx, case_id, actor, result, allow_text)
        return allow_text and verified_restore(tx, case_id, result, material) is not None
    if event["name"] == "query_topology" or "_selection_version" in result:
        return result.get("_selection_version") == topology_version(structure)
    if event["name"] == "assert_structure":
        for operation_result in result["operations"]:
            old = operation_result.get("old", [])
            groups = old if isinstance(old, list) else list(old["supports"])
            if isinstance(old, dict) and "type" in old:
                groups.extend(v for values in old.get("properties", {}).values() for v in values)
            for group in groups:
                for ref in group["sources"]:
                    if ref == "task:question":
                        continue
                    if not material(tx, case_id, ref):
                        return False
    if event["name"] in OBSERVATION_SEARCH_ACTIONS:
        return search_locator_current(tx, case_id, result)
    if event["name"] in OBSERVATION_READ_ACTIONS | {"read_cli"} and "text" in result:
        return allow_text and verified_restore(tx, case_id, result, material) is not None
    if pin := result.get("material_ref"):
        if pin.startswith("window:"):
            return allow_text
        return material(tx, case_id, pin) == pin
    if "text" in result and "observation_id" in result:
        # Text with no substantive durable source cannot be republished after a later turn.
        return False
    return True


def _project_skill_result(result, call, visible, turn, ordinal):
    """Project the recorded action only. Never substitute a newer library resource."""
    if not isinstance(result, dict):
        return result
    if result.get("status") not in {"LOADED", "REUSED"}:
        return {k: v for k, v in result.items() if k != "content_digest"}
    unavailable = {
        "status": "HISTORICAL_SOURCE_UNAVAILABLE",
        "skill_id": result.get("skill_id"), "section_id": result.get("section_id"),
        "message": "Original skill text is incomplete or unverifiable. A new load reads the current version.",
    }
    try:
        request = SkillLoadProposal.model_validate_json(call["function"]["arguments"])
    except ValidationError:
        return unavailable
    if (request.skill_id != result.get("skill_id")
            or (request.section or "SKILL") != result.get("section_id")):
        return unavailable
    # Older tool actions can contain multiple resources. Only their requested text
    # is eligible for historical display. A prose-only reuse cannot prove identity.
    if "knowledge_slices" in result:
        rows = result["knowledge_slices"]
        if not isinstance(rows, list):
            return unavailable
        matches = [
            row for row in rows if isinstance(row, dict)
            and row.get("skill_id") == request.skill_id
            and row.get("section_id") == result["section_id"]
        ]
        if len(matches) != 1:
            return unavailable
        result = {"status": "LOADED", **matches[0]}
    body = result.get("content")
    digest = result.get("content_digest")
    if (result.get("truncated") or not isinstance(body, str) or not body
            or sha256(body.encode()).hexdigest() != digest
            or not result.get("skill_version") or not result.get("source_ref")):
        return unavailable
    projected = {key: result[key] for key in (
        "status", "skill_id", "skill_version", "section_id", "reference_version", "references",
        "applicability_status", "version_verified", "source_ref",
    ) if key in result}
    identity = skill_identity(result)
    if identity in visible:
        return {"status": "ALREADY_VISIBLE", "skill_id": request.skill_id,
                "section_id": result["section_id"], "skill_version": result["skill_version"],
                "content_in": visible[identity], "guidance": "Already loaded. Use the visible skill."}
    visible[identity] = {"turn": turn, "ordinal": ordinal}
    return {**projected, "content": body}


def _project_feedback(event):
    if event.get("reused") and event["name"] == "request":
        return {**event, "status": "UNCHANGED"}
    if event["outcome"] == "REJECTED" and not event.get("detail"):
        stage = "REFERENCE_VALIDATION" if event["reason_code"] == "REFERENCE_DENIED" else "HOST_ADMISSION"
        return {**event, "stage": stage}
    result = event.get("result")
    if not isinstance(result, dict):
        return event
    hidden = {"blob_digest", "archive_revision", "adapter_calls", "usage_uncertain"}
    if event["name"] in {"read_cli"}:
        hidden.add("request")
    value = {
        key: item for key, item in result.items()
        if not key.startswith("_") and key not in hidden and item is not None
    }
    for key in ("hypotheses", "claims"):
        if value.get(key) == []:
            del value[key]
    if event["name"] == "read_cli" and result.get("raw_delivery") == "ALREADY_VISIBLE":
        value["guidance"] = "No new information. The same observation is already visible. Use its existing text."
    if event["name"] == "search_observations" and "match_locations" in result:
        observation = result["observation_id"]
        value = {
            "status": result["status"], "observation": observation,
            "matches": [{
                "line": row["restore"]["line"],
                "read": {"observation": observation,
                         "lines": [max(1, row["restore"]["line"] - row["restore"]["before"]),
                                   row["restore"]["line"] + row["restore"]["after"]]},
            } for row in result["match_locations"]],
            "next_cursor": result["next_cursor"], "meaning": result["meaning"],
        }
        if result["status"] == "REUSED_QUERY":
            value["new_material"] = False
            value["guidance"] = (
                "Same page. Pass next_cursor as cursor with the same observations and query."
                if result["next_cursor"] else
                "Same page. No next page in this search. Use existing matches or change the query."
            )
    if event["name"] == "assert_structure":
        value["operations"] = [
            {key: item for key, item in row.items() if key != "old"}
            for row in result["operations"]
        ]
    return {**event, "result": value}


def visible_message(message, resolve):
    """Filter exact pins and withhold associated text when its disclosure cannot be proven."""
    def allowed(ref):
        try:
            return resolve(ref) == ref
        except PermissionDenied:
            return False

    visible = dict(message)
    for field in ("references", "targets"):
        if field in message:
            visible[field] = [pin for pin in message[field] if allowed(pin)]
            if len(visible[field]) != len(message[field]):
                visible[field + "_withheld"] = True
                visible["body_withheld"] = True
    if message.get("hypothesis") and not allowed(message["hypothesis"]):
        visible.pop("hypothesis")
        visible["body_withheld"] = True
    if visible.get("body_withheld"):
        for field in ("reason", "instruction", "note", "coverage", "verdict"):
            visible.pop(field, None)
    return visible


def message_view(message):
    """Only message reference fields contain Host topology pins."""
    return {**message, **{
        field: [topology_id(ref) for ref in message[field]]
        for field in ("references", "targets") if field in message
    }}


def project_message(tx, case_id, message, pin, resolve):
    if not message.get("verdict"):
        return visible_message(message, pin)
    basis = tx.message(case_id, message["message_id"], include_basis=True)["claim_basis"]

    def citation(ref):
        if ref.startswith("claim:"):
            proof = basis.get(ref)
            if not proof or any(not source_is_current(tx, case_id, source) for source in proof["evidence"]):
                return None
            if resolve(tx, case_id, message["sender"], ref) != ref:
                return None
        return pin(ref)

    return visible_message(message, citation)


def read(tx, case_id, actor, *, kinds=None):
    """Read this role's ordered execution history, not a projection or a transferable grant."""
    inbox = dict(tx.confirmed(case_id, actor))
    for sequence, event in tx.actor_events(case_id, actor, kinds=kinds):
        item = dict(event, sequence=sequence)
        if event["kind"] == "response":
            _, item["message"], item["finished"] = tx.turn(case_id, event["turn"])
        elif event["kind"] == "action":
            _, reply, _ = tx.turn(case_id, event["turn"])
            item["call"] = reply["tool_calls"][event["ordinal"]]
        elif event["kind"] == "delivery":
            received = []
            for seq in event["confirmed"]:
                notice = inbox.get(seq)
                if notice is None:
                    continue
                if "message_id" in notice:
                    msg = tx.message(case_id, notice["message_id"])
                    if msg["receiver"] != actor:
                        continue
                    pins = event["references"].get(str(seq), ())
                    msg = visible_message(msg, lambda ref, pins=pins: ref if ref in pins else None)
                    received.append(msg)
                else:
                    received.append(notice)
            item["received"] = received
        elif "message_id" in event:
            item["message"] = tx.message(case_id, event["message_id"])
        yield item
