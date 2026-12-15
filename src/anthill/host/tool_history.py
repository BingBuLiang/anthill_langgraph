"""Project existing tool and message history under current delivery permissions."""

from hashlib import sha256
from json import dumps

from pydantic import ValidationError

from anthill.contracts.errors import ContractViolation, DomainError, PermissionDenied
from anthill.evidence.proposals import (
    CONTEXT_RECALL_ACTIONS,
    OBSERVATION_READ_ACTIONS,
    OBSERVATION_SEARCH_ACTIONS,
)
from anthill.evidence.tools import verified_restore
from anthill.host.diagnosis_context import diagnosis_context
from anthill.host.evidence_access import search_locator_current
from anthill.host.history import (
    COGNITION_WRITE_EVENTS,
    STRUCTURED_READ_EVENTS,
    material_delivered,
    read,
    source_only_refs,
)
from anthill.host.report_authority import (
    GENERAL,
)
from anthill.host.scope import initialize_scope
from anthill.host.session import project_message
from anthill.knowledge.tools import SkillLoadProposal
from anthill.network.reads import READ_CLI
from anthill.topology.versions import topology_rows, topology_version


def history_hooks(*, authorize, resolve, material, snapshot, workbench_enabled, capabilities,
                  epochs, store, allow_model_raw_output, skills, roles, catalog):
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
            if ref.startswith(("ev:", "span:")):
                return material(tx, case_id, ref)
            return resolve(tx, case_id, actor, ref)

        visible = project_message(tx, case_id, message, pin, resolve)
        if "reviews" in visible:
            received = material_delivered(tx, case_id, actor)
            for item in visible["reviews"]:
                if indirect := source_only_refs(item["references"], received):
                    item["source_only_refs"] = indirect
        if any(ref.startswith(("ev:", "span:")) for ref in visible["references"]):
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
        if event["name"] in CONTEXT_RECALL_ACTIONS and "result" in event:
            target = event["result"]["target"]
            if target["kind"] == "message":
                return target["ref"]
        return None

    def native_history(tx, case_id, actor, history, structure, resident):
        from anthill.host.native_tools import tool_result

        messages, replayed, material_refs = [], {}, set()
        # Only complete bodies emitted into this very request justify a shorter result.
        visible_bodies = {}
        visible_reports = {}
        actions = {(e["turn"], e["ordinal"]): e for _, batch in history for e in batch}
        for entry in read(tx, case_id, actor, kinds=("delivery", "response")):
            if entry["kind"] == "delivery":
                received = []
                for item in entry["received"]:
                    if "message_id" not in item:
                        received.append({"system": item})
                    elif visible := historical_message(tx, case_id, actor, item):
                        received.append({"message": visible})
                        if "reviews" in visible:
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
                    safe = _feedback_current(event, material, tx, case_id, structure)
                    if event["name"] == "list_commands" and "result" in event:
                        row = event["result"]
                        try:
                            safe = set(row["commands"]) <= set(catalog(tx, case_id, actor, row["device"]))
                        except DomainError:
                            safe = False
                    if issue := cli_denial(event):
                        task = tx.get(case_id).task
                        device = issue["device"]
                        safe = safe and task.can_read(device) and (
                            READ_CLI in task.allowed_operations and READ_CLI not in task.denied_operations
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
                            value = {**value, "result": {**value["result"], "messages": [msg]}}
                    if safe:
                        replayed[event["turn"], ordinal] = call["id"]
                        result = value.get("result")
                        if (event["name"] in OBSERVATION_READ_ACTIONS | {"read_cli"}
                                and isinstance(result, dict)
                                and isinstance(text := result.get("text"), str)
                                and (pin := result.get("material_ref"))):
                            material_refs.add(pin)
                            if resident.get(pin) == text:
                                value = {**value, "result": {
                                    **{key: val for key, val in result.items() if key != "text"},
                                    "text_in_workbench": True,
                                }}
                messages.append(tool_result(call["id"], {
                    key: val for key, val in value.items()
                    if key not in {"actor", "kind", "ordinal", "turn"}
                }))
        return messages, replayed, material_refs

    def project(tx, case_id, actor, history):
        view = snapshot(tx, case_id)
        structure = view[3].citation_basis()
        topology_pins = {ref: f"{ref}@{topology_version(basis)}" for ref, basis in structure.items()}
        output, refs = {}, set()
        if workbench_enabled:
            from anthill.workbench.projection import project_case
            _, budget = tx.budget(case_id)
            output, refs = project_case(
                tx, case_id, actor, history, view, budget,
                task_hints=initialize_scope(task=view[0].task, case_id=case_id, known_topology=view[0].task.readable_devices),
                capabilities=capabilities, epochs=epochs,
                store=store, material=material, allow_raw=allow_model_raw_output,
            )
            # The transport status alone cannot distinguish CLI errors from command output.
            cli_status = {obs.observation_id: obs.payload["cli_status"] for obs in view[4]
                          if obs.operation == READ_CLI and obs.payload.get("cli_status")}
            for summary in output.get("observation_summary", ()):
                if status := cli_status.get(summary["observation_id"]):
                    summary["cli_status"] = status
        if "load_skill" in roles.get(tx.instances(case_id)[actor]["capability"]).tool_tags:
            output["skill_catalog"] = skills.catalog()
        resident = {
            window["evidence_ref"]: window["text"]
            for window in output.get("evidence_working_set", ())
            if "evidence_ref" in window and "text" in window
        }
        output["native_history"], replayed, history_refs = native_history(
            tx, case_id, actor, history, structure, resident,
        )
        refs.update(history_refs)
        output["source_revision"] = source_revision(tx, case_id)
        if tx.instances(case_id)[actor]["capability"] == GENERAL:
            graph_pins = {node["version_ref"] for node in output.get("cognition", {}).get("nodes", ())
                          if node.get("kind") == "hypothesis"}
            diagnostic = diagnosis_context(
                tx, view[0], actor, structure, graph_pins=graph_pins,
            )
            output.update(diagnostic)
            refs.update(row["version_ref"] for row in diagnostic["diagnostic_hypotheses"])
            # The existing wire receipt prevents repeating an acknowledged advisory
            # when a truncated response leaves the previous action history unchanged.
            refs.update(row["result_ref"] for row in diagnostic.get("diagnostic_coverage", ()))
        feedback = []
        for _, events in history[-1:]:
            for row in events:
                if cli_denial(row) and (row["turn"], row["ordinal"]) not in replayed:
                    continue  # Its historical command catalog is no longer authorized.
                if _feedback_current(row, material, tx, case_id, structure):
                    feedback.append(_project_feedback(row))
                elif row["name"] in OBSERVATION_READ_ACTIONS | {"read_cli"}:
                    feedback.append({**row, "result": {"status": "ARCHIVE_SOURCE_UNAVAILABLE",
                        "guidance": "The previous result cannot be safely delivered; obtain current evidence."}})
        for event in feedback:
            if event["name"] == "list_commands" and isinstance(result := event.get("result"), dict):
                allowed = catalog(tx, case_id, actor, result["device"])
                if not set(result["commands"]).issubset(allowed):
                    raise PermissionDenied("REPLAY_CATALOG_AUTHORITY_CHANGED")
        output["feedback"] = []
        for event in feedback:
            call_id = replayed.get((event["turn"], event["ordinal"]))
            if call_id is None:
                output["feedback"].append(event)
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
            output["feedback"].append(receipt)
        for event in feedback:
            result = event.get("result")
            if isinstance(result, dict) and "material_ref" in result:
                refs.add(result["material_ref"])
            if event["name"] == "query_topology" and isinstance(result, dict):
                refs.update(topology_pins[key] for key in topology_rows(result) if key in topology_pins)
            if event["name"] in COGNITION_WRITE_EVENTS and isinstance(result, dict):
                refs.update(pin for key in ("claims", "hypotheses") for pin in result.get(key, ()))
        # Source citations explain provenance. Seeing one in the graph or a report
        # does not grant a new receipt for its underlying text.
        received = material_delivered(tx, case_id, actor) | refs
        for node in output.get("cognition", {}).get("nodes", ()):
            if node.get("kind") == "evidence" and node.get("ref") not in received:
                node["source_only"] = True
        output["material_refs"] = sorted(refs)
        return output

    return project, recalled_message


def _feedback_current(event, material, tx, case_id, structure):
    result = event.get("result")
    if not isinstance(result, dict):
        return True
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
        return verified_restore(tx, case_id, result, material) is not None
    if pin := result.get("material_ref"):
        return material(tx, case_id, pin) == pin
    if "text" in result and "observation_id" in result:
        # Text with no substantive durable source cannot be republished after a later turn.
        return False
    return True


def source_revision(tx, case_id):
    return {
        "case": tx.get(case_id).revision,
        "topology": topology_version(tx.topology(case_id).model_dump(mode="json")),
    }


def _project_skill_result(result, call, visible, turn, ordinal):
    """Project the recorded action only. Never substitute a newer library resource."""
    if not isinstance(result, dict) or result.get("status") not in {"LOADED", "REUSED"}:
        return result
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
        "applicability_status", "version_verified", "source_ref", "content_digest",
    ) if key in result}
    if digest in visible:
        return {**projected, "status": "ALREADY_VISIBLE", "content_in": visible[digest],
                "guidance": "Use the currently available skill content."}
    visible[digest] = {"turn": turn, "ordinal": ordinal}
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
    if event["name"] in STRUCTURED_READ_EVENTS | {"read_cli"}:
        hidden.add("request")
    value = {
        key: item for key, item in result.items()
        if not key.startswith("_") and key not in hidden and item is not None
    }
    for key in ("hypotheses", "claims"):
        if value.get(key) == []:
            del value[key]
    if event["name"] == "read_cli" and result.get("raw_delivery") == "ALREADY_VISIBLE":
        value["guidance"] = "This command returned the same snapshot. Use the existing observation."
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


def require_current_basis(tx, case_id, actor, *, topology=True, topology_chain=False):
    turn = tx.instances(case_id)[actor]["turn"]
    basis = tx.turn_basis(case_id, turn)
    current = source_revision(tx, case_id)
    if not basis or basis.get("case") != current["case"]:
        raise ContractViolation("MODEL_CASE_CONTEXT_CHANGED")
    if not topology:
        return
    expected = basis.get("topology")
    if topology_chain:
        for action in tx.actions(case_id, turn):
            if action["name"] not in {"record_topology", "correct_topology"} or action["outcome"] != "EXECUTED":
                continue
            transition = action.get("result", {}).get("_topology_transition")
            if transition:
                before, after = transition
                if before != expected:
                    raise ContractViolation("TOPOLOGY_CONTEXT_CHANGED")
                expected = after
    if expected != current["topology"]:
        raise ContractViolation("TOPOLOGY_CONTEXT_CHANGED")
