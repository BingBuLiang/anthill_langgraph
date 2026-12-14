"""Per-role interaction facts backed by the existing turn, event and message journal."""

from hashlib import sha256
from json import dumps, loads

from anthill.communication.messages import ACTIONS
from anthill.contracts.errors import PermissionDenied
from pydantic import ValidationError

from anthill.evidence.coverage import range_gaps
from anthill.evidence.proposals import (
    CONTEXT_RECALL_ACTIONS, OBSERVATION_READ_ACTIONS, OBSERVATION_SEARCH_ACTIONS,
    ReadObservation, SearchObservations, compile_read_observation, compile_search_observations,
)
from anthill.evidence.requests import ReadEvidenceAction, SearchEvidenceAction
from anthill.topology.versions import entity_ref, topology_version

SCOPING = "diagnosis.scoping"
HANDOFF_ATTEMPTS = 3
STALL_ROUNDS = 3


def material_delivered(tx, case_id, actor):
    """Host-confirmed model input, never a mere tool execution or queued projection."""
    return {
        ref
        for event in tx.diagnosis_events(case_id)
        if event["kind"] == "material_delivered" and event["actor"] == actor
        for ref in event["refs"]
    } | {
        pin for _, pins in delivered_messages(tx, case_id, actor) for pin in pins
        if pin.startswith(("claim:", "hyp:", "topology:"))
    }


def source_only_refs(pins, received):
    """Only annotate already visible citations. This confers no authority or receipt."""
    return [pin for pin in pins if pin.startswith(("ev:", "span:")) and pin not in received]


def visible_message(message, resolve, *, citation=None):
    """Narrow the supplied pins without changing the message or expanding a receipt."""
    visible = dict(message)
    for field in ("references", "targets"):
        if field not in message:
            continue
        pins = []
        for ref in message[field]:
            try:
                if resolve(ref) == ref:
                    pins.append(ref)
            except PermissionDenied:
                continue
        visible[field] = pins
        if len(pins) < len(message[field]):
            visible[field + "_withheld"] = True
    if visible.get("references_withheld") or visible.get("targets_withheld"):
        # Free text cannot be partitioned safely by citation. Withhold the affected body.
        visible.pop("content", None)
        visible.pop("reason", None)
        visible["body_withheld"] = True
    if "reviews" in message:
        visible["reviews"] = [visible_message(item, citation or resolve) for item in message["reviews"]]
    return visible


def delivered_messages(tx, case_id, actor):
    """Actual recipient confirmations paired with the pins visible on that exact delivery."""
    inbox = dict(tx.confirmed(case_id, actor))
    for receipt in tx.diagnosis_events(case_id):
        if receipt["kind"] != "delivery" or receipt["actor"] != actor:
            continue
        for sequence in receipt["confirmed"]:
            event = inbox.get(sequence)
            if event is not None and "message_id" in event:
                yield event["message_id"], receipt["references"].get(str(sequence), ())


def delivered_requests(tx, case_id, actor):
    return {
        event["message_id"] for _, event in tx.confirmed(case_id, actor)
        if "message_id" in event and tx.message(case_id, event["message_id"])["primitive"] == "REQUEST"
    }


# Old journal events remain readable; these sets are never used for tool registration.
STRUCTURED_READ_EVENTS = frozenset({"read_network_state", "read_network"})
CANCEL_EVENTS = frozenset({"cancel_request", "cancel"})
COGNITION_WRITE_TOOLS = frozenset({"record_claims", "record_hypotheses", "revise_hypothesis"})
COGNITION_WRITE_EVENTS = COGNITION_WRITE_TOOLS | {"submit_claims", "propose_hypotheses"}


TOPOLOGY_WRITE_EVENTS = frozenset({"record_topology", "correct_topology", "assert_structure"})


def structure_changed(result):
    rows = result.get("_operations", result.get("operations", ()))
    return any(row.get("ok") and row.get("changed") for row in rows)


def new_observation(result):
    """A new usable network read, independent of transport or archive success."""
    return bool(
        result.get("observation_id") and result.get("status") == "SUCCEEDED"
        and result.get("evidence_status") in {"ACQUIRED", "INCOMPLETE"}
        and result.get("cli_status") in {None, "OUTPUT_PRESENT"}
        and not result.get("error_code") and not result.get("reused")
        and result.get("raw_delivery") != "ALREADY_VISIBLE"
        and (result.get("adapter_calls") if result.get("physical_reads") is None
             else result["physical_reads"])
    )


def scoping_handoff(journal, *, observations=()):
    """Derive the next initial handoff attempt from committed exchanges, including on restart."""
    by_id = {obs.observation_id: obs for obs in observations}
    seen = set()
    archive_intervals = {}
    pending = None
    idle = 0
    for event in journal:
        if event.get("actor") != SCOPING:
            continue
        kind = event["kind"]
        if kind == "invoked" and (offer := event.get("handoff")):
            # The caller has checked the owner. Only unsuccessful attempts can still be active.
            pending = offer["reason_code"], offer["attempt"] + 1
        elif kind == "response":
            idle += 1
            if event["outcome"] == "NO_ACTION" and not pending:
                pending = "NO_ACTION", 1
        elif kind == "action":
            name = event["name"]
            if (name == "handoff" and event["outcome"] == "REJECTED"
                    and pending in (None, ("WAIT", 1))):
                pending = "HANDOFF_REJECTED", 2
            if name == "wait" and event["outcome"] == "ACCEPTED" and not pending:
                pending = "WAIT", 1
            result = event.get("result")
            if event["outcome"] != "EXECUTED" or not isinstance(result, dict):
                continue
            new_region = None
            if name in OBSERVATION_READ_ACTIONS | {"read_cli"} and "text" in result:
                observation = by_id.get(result.get("observation_id"))
                digest = result.get("_archive_digest")
                start, end = result.get("start_byte"), result.get("end_byte")
                if (digest and result.get("observation_id") and type(start) is int and type(end) is int
                        and 0 <= start < end
                        and (not observation or observation.payload.get("cli_status") in {None, "OUTPUT_PRESENT"})):
                    key = (result["observation_id"], result.get("stream"), digest)
                    ranges = archive_intervals.setdefault(key, [])
                    new_region = bool(range_gaps((start, end), ranges))
                    ranges.append((start, end, ""))
            if name in STRUCTURED_READ_EVENTS | {"read_cli"}:
                if new_observation(result):
                    # A refreshed request can produce the same capture under a new observation ID.
                    request = result.get("request", {})
                    observation = by_id.get(result["observation_id"])
                    digest = result.get("_archive_digest")
                    if not digest and observation:
                        digest = sha256(dumps(observation.payload, sort_keys=True).encode()).hexdigest()
                    key = (name, request.get("device"), request.get("operation"),
                           dumps(request.get("args"), sort_keys=True), digest or result["observation_id"])
                    if key not in seen:
                        idle = 0
                        seen.add(key)
                if ref := result.get("material_ref"):
                    seen.add(ref)
            elif name in TOPOLOGY_WRITE_EVENTS and structure_changed(result):
                idle = 0
            elif name in OBSERVATION_READ_ACTIONS | {"inspect_evidence", "load_skill"}:
                # Skill actions keep the original body even when the wire says ALREADY_VISIBLE.
                ref = result.get("content_digest" if name == "load_skill" else "material_ref")
                observation = by_id.get(result.get("observation_id"))
                if observation and observation.payload.get("cli_status") not in {None, "OUTPUT_PRESENT"}:
                    continue
                if (ref and ref not in seen and new_region is not False and not result.get("reused_result")
                        and not result.get("reused") and result.get("raw_delivery") != "ALREADY_VISIBLE"
                        and result.get("status") not in {"ALREADY_VISIBLE", "REUSED", "FAILED"}):
                    idle = 0
                    seen.add(ref)
    if pending:
        return pending
    if idle >= STALL_ROUNDS:
        return "SCOPING_STALLED", 1
    return None


def _denied_cli_key(event, calls):
    """Compare deterministic admission failures, not failed output or network facts."""
    if (event["name"], event["outcome"], event.get("reason_code")) != (
        "read_cli", "REJECTED", "COMMAND_FAMILY_DENIED",
    ):
        return None
    try:
        args = loads(calls[event["turn"], event["ordinal"]]["function"]["arguments"])
        detail = event["detail"][0]
        command = " ".join(args["command"].split())
        return (detail["device"], command, tuple(detail["allowed_commands"]))
    except (IndexError, KeyError, TypeError, ValueError):
        return None


def repeated_verifier_stall(journal, actor, request_id, history, *, execution):
    """Only matching, whole turns under the same assignment and execution conditions."""
    rounds, actions, previous = 0, set(), None
    calls = None
    for event in reversed(journal):
        if event.get("actor") != actor:
            continue
        if event["kind"] == "action":
            result = event.get("result")
            if (event["name"] in OBSERVATION_SEARCH_ACTIONS and event["outcome"] == "EXECUTED"
                    and isinstance(result, dict) and result.get("status") == "REUSED_QUERY"):
                actions.add(("REPEATED_SEARCH", result["observation_id"], result["archive_revision"],
                             tuple(result["scanned_range"]), result.get("next_cursor")))
            elif event.get("reason_code") == "COMMAND_FAMILY_DENIED":
                if calls is None:
                    calls = {
                        (action["turn"], action["ordinal"]): call
                        for reply, events in history()
                        for call, action in zip(reply.get("tool_calls", ()), events)
                    }
                if not (key := _denied_cli_key(event, calls)):
                    return None
                actions.add(("REPEATED_COMMAND_DENIAL", *key))
            else:
                return None
        elif event["kind"] == "invoked":
            basis = (event.get("basis") or {}).get("execution")
            if (not actions or event.get("selected") or event.get("report_opportunity")
                    or event.get("bindings", {}).get("report") != request_id
                    or previous is not None and previous != (actions, basis)
                    or (any(key[0] == "REPEATED_COMMAND_DENIAL" for key in actions)
                        and (basis is None or basis != execution))):
                return None
            rounds += 1
            if rounds == STALL_ROUNDS:
                # Corrections and later searches stay ordinary for this request,
                # including after restart. A new request has its own identity.
                if any(
                    row["kind"] == "invoked" and row.get("report_opportunity")
                    and row["actor"] == actor and row.get("bindings", {}).get("report") == request_id
                    for row in journal
                ):
                    return None
                return ("REPEATED_COMMAND_DENIAL" if any(
                    key[0] == "REPEATED_COMMAND_DENIAL" for key in actions
                ) else "REPEATED_SEARCH")
            previous, actions = (actions, basis), set()
    return None


def topology_discovery_feedback(journal, actor):
    """Advisory projection from recorded actions, never a condition on execution."""
    threshold = 3
    observed = at_last_invocation = 0
    for event in journal:
        kind = event["kind"]
        if kind == "invoked" and event["actor"] == actor:
            at_last_invocation = observed
        if kind != "action" or event["outcome"] != "EXECUTED":
            continue
        result = event.get("result")
        if not isinstance(result, dict):
            continue
        if event["name"] in TOPOLOGY_WRITE_EVENTS:
            if structure_changed(result):
                observed = at_last_invocation = 0
        elif (event["actor"] == actor and event["name"] in {"read_cli", "read_network"}
              and new_observation(result)):
            observed += 1
    if observed // threshold <= at_last_invocation // threshold:
        return None
    return {
        "kind": "TOPOLOGY_UPDATE_SUGGESTED",
        "new_observations_since_topology_update": observed,
        "guidance": "Check whether the new observations establish or revise any task-relevant "
                    "structure. Use record_topology or correct_topology for grounded changes; otherwise "
                    "continue investigating or hand off when ready. Do not invent relationships.",
    }


def repetition_feedback(history, *, journal=(), actor=None, execution=None):
    """Count equivalent executions of the latest actions without inferring cognitive progress."""
    if not history:
        return None

    # Changes are local to referenced objects. Never put private records or arguments on the wire.
    positions, changed, dependencies = {}, {}, {}
    delivered, attachments = set(), {}
    boundary, same_execution = 0, True
    for pos, row in enumerate(journal, 1):
        kind = row["kind"]
        if kind == "invoked" and row["actor"] == actor:
            same_execution = (row.get("basis") or {}).get("execution") == execution
            if not same_execution:
                boundary = pos
        elif kind == "action" and row["actor"] == actor:
            if not same_execution:
                boundary = pos + 1
            positions[row["turn"], row["ordinal"]] = pos
            result = row.get("result")
            if isinstance(result, dict) and "text" in result and result.get("material_ref"):
                attachments[result["material_ref"]] = pos
                changed[result["material_ref"]] = pos
        elif kind == "read_attribution" and row["actor"] == actor:
            for pin in row["hypothesis_refs"]:
                changed[pin.partition("@")[0]] = pos
        elif kind in {"material_delivered", "delivery"} and row["actor"] == actor:
            # A message's source citations do not confer delivery of the raw evidence.
            pins = row["refs"] if kind == "material_delivered" else (
                pin for refs in row["references"].values() for pin in refs
                if pin.startswith(("hyp:", "claim:", "topology:"))
            )
            for pin in pins:
                if pin not in delivered:
                    changed[pin.partition("@")[0]] = pos
                    delivered.add(pin)
        elif kind == "cognition_committed" and row.get("changed", True):
            payload = row["payload"]
            for item in (*payload["hypotheses"], *payload["claims"]):
                changed[item["ref"]] = pos
            for edge in payload["relations"]:
                target = edge["target"]["ref"]
                changed[target] = pos
                dependencies.setdefault(target, []).append(edge["source"]["ref"])
        elif kind == "result_proposed" and row["actor"] == actor:
            dependencies[row["ref"]] = [row["proposal"]]
            changed["finish"] = pos
        elif kind == "closed":
            changed[row["request_id"]] = pos

    def current_name(name):
        if name in CANCEL_EVENTS:
            return "cancel_request"
        if name in STRUCTURED_READ_EVENTS:
            return "read_network_state"
        if name == "propose_result":
            return "save_diagnosis"
        if name == "submit_claims":
            return "record_claims"
        if name == "propose_hypotheses":
            return "record_hypotheses"
        if name in OBSERVATION_READ_ACTIONS:
            return "read_observation"
        if name in OBSERVATION_SEARCH_ACTIONS:
            return "search_observations"
        if name in CONTEXT_RECALL_ACTIONS:
            return "recall_context"
        return name

    def since(name, args, result):
        start = max(boundary, changed.get(name, 0))
        pending, seen = [args], set()
        if isinstance(result, dict):
            # For cached reads, the acquisition itself is the first execution.
            if name in OBSERVATION_READ_ACTIONS | STRUCTURED_READ_EVENTS | {"read_cli"}:
                start = max(start, attachments.get(result.get("material_ref"), 0))
            elif result.get("material_ref"):
                pending.append(result["material_ref"])
        while pending:
            value = pending.pop()
            if isinstance(value, dict):
                pending.extend(value.values())
            elif isinstance(value, (list, tuple)):
                pending.extend(value)
            elif isinstance(value, str) and ":" in value:
                ref = value.partition("@")[0]
                if ref not in seen:
                    seen.add(ref)
                    start = max(start, changed.get(ref, 0))
                    pending.extend(dependencies.get(ref, ()))
        return start

    def identify(call):
        fn = call["function"]
        name = fn["name"]
        try:
            args = loads(fn["arguments"])
        except (TypeError, ValueError, RecursionError):
            return (current_name(name), fn["arguments"]), {}
        if isinstance(args, dict):
            if name in STRUCTURED_READ_EVENTS | {"read_cli"}:
                args.pop("purpose", None)
                if args.pop("refresh_reason", None):
                    args["refresh_reason"] = True
                for key in ("hypothesis_refs", "evidence_refs"):
                    if args.get(key) == []:
                        args.pop(key)
            if name in OBSERVATION_READ_ACTIONS | OBSERVATION_SEARCH_ACTIONS:
                try:
                    if name in OBSERVATION_READ_ACTIONS:
                        internal = (compile_read_observation(ReadObservation.model_validate(args))
                                    if name == "read_observation" else ReadEvidenceAction.model_validate(args))
                    else:
                        internal = (compile_search_observations(SearchObservations.model_validate(args))
                                    if name == "search_observations" else SearchEvidenceAction.model_validate(args))
                    args = internal.model_dump(mode="json", exclude_none=True)
                except ValidationError:
                    pass  # Preserve the rejected payload's identity without treating it as executable.
            elif name in CONTEXT_RECALL_ACTIONS | {"query_topology"}:
                args = {k: v for k, v in args.items() if v is not None}
            if name == "finish":
                args.pop("content", None)
                args.pop("note", None)  # FINISH selects immutable Results.
                if "results" in args and "references" not in args:
                    args["references"] = args.pop("results")
            if name in ACTIONS:
                for field in ("references", "targets"):
                    if isinstance(args.get(field), list):
                        args[field] = sorted(args[field], key=str)
        return (current_name(name), dumps(args, sort_keys=True)), args

    def outcome(event):
        name, result = event["name"], event.get("result")
        fresh = False
        if isinstance(result, dict):
            if name in OBSERVATION_READ_ACTIONS | STRUCTURED_READ_EVENTS | {"read_cli"}:
                fresh = ("text" in result or result.get("raw_delivery") == "ATTACHED"
                         or bool(result.get("physical_reads")))
                if name == "read_observation" and result.get("reused"):
                    fresh = False
                if result.get("material_ref") and (name in OBSERVATION_READ_ACTIONS or
                        result.get("raw_delivery") in {"ATTACHED", "ALREADY_VISIBLE"}):
                    result = {key: result.get(key) for key in (
                        "material_ref", "observation_id", "stream", "start_byte", "end_byte",
                        "cli_status", "error_code", "evidence_refs",
                    )}
                else:
                    result = {k: v for k, v in result.items() if k not in {
                        "request", "adapter_calls", "physical_reads", "reused", "text",
                        "_archive_digest", "_archive_stamp",
                    }}
            elif name in TOPOLOGY_WRITE_EVENTS:
                fresh = structure_changed(result)
            elif name in COGNITION_WRITE_EVENTS:
                fresh = result.get("status") not in {"REJECTED", "UNCHANGED", "FAILED"}
            elif name in OBSERVATION_SEARCH_ACTIONS | {"query_topology"}:
                ignored = {"reused_result", "_selection_version"}
                result = {k: v for k, v in result.items() if k not in ignored}
        signature = (event["outcome"], event.get("reason_code"), event.get("detail"),
                     event.get("guidance"), result)
        return signature, fresh

    # Scan backwards once for the latest distinct actions. A changed result or actual
    # acquisition starts a new series for that key only. Include its first execution.
    counts, latest, stopped = {}, {}, set()
    tools = {current_name(event["name"]) for event in history[-1][1]}
    for offset, (reply, events) in enumerate(reversed(history)):
        calls = reply.get("tool_calls", ())
        if not offset and len(calls) != len(events):
            return None
        if offset and not latest.keys() - stopped:
            break
        for i in reversed(range(len(calls))):
            call = calls[i]
            if offset and current_name(call["function"]["name"]) not in tools:
                continue
            key, args = identify(call)
            if key[0] == "request" and i < len(events) and events[i].get("request_id"):
                # The accepted ID captures exact bindings and changes on reopening.
                key = ("request", events[i]["request_id"])
            if key in stopped or offset and key not in latest:
                continue
            if i >= len(events) or current_name(events[i]["name"]) != key[0]:
                stopped.add(key)
                continue
            event = events[i]
            signature, fresh = outcome(event)
            if key not in latest:
                if fresh or (
                    key[0] in (ACTIONS.keys() | {"cancel_request"}) and key[0] != "request" and event["outcome"] == "ACCEPTED"
                ):
                    stopped.add(key)
                    continue
                latest[key] = call, event, signature, since(key[0], args, event.get("result"))
                counts[key] = 0
            _, _, expected, start = latest[key]
            pos = positions.get((event["turn"], event.get("ordinal", i)), 0)
            if signature != expected or pos < start:
                stopped.add(key)
                continue
            counts[key] += 1
            if fresh:
                stopped.add(key)

    notices = []
    for key in reversed(latest):
        if counts[key] < 2:
            continue
        call, event, _, _ = latest[key]
        name, status = key[0], event["outcome"]
        result = event.get("result")
        result = result if isinstance(result, dict) else {}
        detail = next(iter(event.get("detail") or ()), {})
        if name in TOPOLOGY_WRITE_EVENTS:
            detail = next(iter(result.get("errors", ())), next(
                (row for row in result.get("operations", ()) if row.get("code")), detail,
            ))
        code = event.get("reason_code") or detail.get("code") or result.get("error_code")
        notice = {"tool": name, "last_tool_call_id": call["id"], "count": counts[key],
                  "outcome": status, "status": result.get("status", status)}
        if "ALREADY_VISIBLE" in (result.get("raw_delivery"), result.get("status")):
            notice.update(
                status="ALREADY_VISIBLE", new_material=False,
                reason="The same material is already visible. No new text or observation.",
            )
        elif name == "request" and status == "ACCEPTED":
            notice.update(reason="Equivalent REQUEST accepted again.")
            if event.get("reused"):
                notice.update(
                    request_id=event["request_id"], delivery_status=event["delivery_status"],
                    reason="Reused the open REQUEST. No new message was queued.",
                )
        elif code or status in {"REJECTED", "FAILED"} or result.get("status") in {
            "REJECTED", "FAILED", "READ_FAILED"
        }:
            notice.update(reason="The same error remains unresolved. No new successful result.",
                          reason_code=code or result.get("status", status))
            if status == "REJECTED":
                notice["new_material"] = False
            for field in ("field_path", "repair"):
                if field in detail:
                    notice[field] = detail[field]
            if "path" in detail:
                notice["field_path"] = detail["path"]
            notice.setdefault("repair", name)
            advice = (detail.get("guidance") or detail.get("next_step") or detail.get("detail") or event.get("guidance")
                      or detail.get("message"))
            if name == "finish" and (detail.get("repair") in {"Result", "reasoning"} or code in {
                "DIAGNOSIS_BASIS_NOT_DELIVERED", "CTBENCH_ANSWER_FIELDS",
            }):
                notice.update(
                    repair=detail.get("repair", "Result"),
                    reason="The Result is unchanged. Repeating FINISH cannot repair this error.",
                )
                if not detail.get("repair"):
                    advice = "Correct the field with save_diagnosis and select the new Result."
            if advice:
                notice["guidance"] = advice
            elif detail.get("reason"):
                notice["guidance"] = "See the admission reason and commands in the tool response."
        else:
            notice.update(reason="Same execution result. No distinct result recorded.")
        if result.get("cli_status"):
            notice["cli_status"] = result["cli_status"]
        notices.append(notice)
    if not notices:
        return None
    if len(notices) == 1:
        return {"kind": "REPEATED_TOOL_ACTION", **notices[0]}
    return {"kind": "REPEATED_TOOL_BATCH", "actions": notices}


def _confirmed_material(tx, case_id, workbench, materials):
    """Archive only exact delivered topology rows and mark actually present raw text."""
    candidates = [event.get("result") for event in workbench.get("feedback", ())]
    candidates.extend(workbench.get("evidence_working_set", ()))
    for item in workbench.get("native_history", ()):
        if item["role"] == "tool":
            candidates.append(loads(item["content"]).get("result"))
    pending = {ref for ref in materials if ref.startswith("topology:")}
    if pending:
        for row in tx.diagnosis_events(case_id):
            if row["kind"] == "topology_archived":
                pending.difference_update(row["entities"])
    if pending:
        entities = {}
        for view in [workbench.get("topology", {}), *candidates]:
            if not isinstance(view, dict):
                continue
            for kind in ("node", "edge"):
                for row in view.get(kind + "s", ()):
                    if not isinstance(row, dict) or not row.get("supports"):
                        continue
                    pin = f"{entity_ref(kind, row['id'])}@{topology_version(row)}"
                    if pin in pending:
                        entities[pin] = row
        if entities:
            tx.record(case_id, kind="topology_archived", entities=entities)
    spans = set()
    for result in candidates:
        if not isinstance(result, dict) or not isinstance(text := result.get("text"), str):
            continue
        pin = result.get("material_ref") or result.get("evidence_ref")
        if pin not in materials or pin in spans or not pin.startswith("span:"):
            continue
        span = tx.span(case_id, pin)
        if span and sha256(text.encode()).hexdigest() == span.slice_digest:
            spans.add(pin)
    return sorted(spans)


def raw_span_visible(tx, case_id, actor, pin):
    turn = tx.instances(case_id)[actor]["turn"]
    return turn is not None and any(
        row["kind"] == "material_delivered" and row["turn"] == turn and pin in row.get("raw_spans", ())
        for _, row in tx.actor_events(case_id, actor)
    )


def confirm_delivery(tx, case_id, actor, turn, context, confirmed, materials):
    """Do not turn a selected inbox entry or a projected reference into a receipt."""
    selected = {item["sequence"] for item in context["events"]}
    if not (
        isinstance(confirmed, (list, tuple))
        and all(type(item) is int and item in selected for item in confirmed)
        and isinstance(materials, (list, tuple))
        and all(isinstance(ref, str) and ref in context["workbench"].get("material_refs", ())
                for ref in materials)
    ):
        return False
    notices = {item["result_ref"] for item in context["workbench"].get("diagnostic_coverage", ())}
    if any(pin.startswith("result:") and pin not in notices for pin in materials):
        return False
    receipts = [e["sequence"] for e in context["events"] if e["sequence"] in confirmed]
    tx.confirm(case_id, actor, turn, receipts)
    if selected:
        references = {
            str(e["sequence"]): (
                [r["target_ref"] for r in e["message"]["reviews"] if not r.get("body_withheld")]
                if "reviews" in e["message"] else [
                    *e["message"]["references"], *e["message"].get("targets", ()),
                ]
            ) for e in context["events"]
            if e["sequence"] in receipts and "message" in e
        }
        tx.record(case_id, kind="delivery", turn=turn, actor=actor,
                  confirmed=receipts, references=references)
    if materials:
        raw = _confirmed_material(tx, case_id, context["workbench"], set(materials))
        tx.record(case_id, kind="material_delivered", actor=actor, turn=turn, refs=list(materials),
                  **({"raw_spans": raw} if raw else {}))
    return True


def record_reply(tx, case_id, actor, turn, message):
    """The reply lives only in model_turns; this marker fixes its position in the journal."""
    tx.save_reply(case_id, turn, message)
    tx.record(case_id, kind="response", actor=actor, turn=turn,
              outcome="ACTIONS" if message.get("tool_calls") else "NO_ACTION")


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
                    if "reviews" in msg:
                        for review in msg["reviews"]:
                            if review["target_ref"] not in pins:
                                review.update(references=[], references_withheld=True, body_withheld=True)
                                review.pop("reason", None)
                    else:
                        msg = visible_message(msg, lambda ref, pins=pins: ref if ref in pins else None)
                    received.append(msg)
                else:
                    received.append(notice)
            item["received"] = received
        elif "message_id" in event:
            item["message"] = tx.message(case_id, event["message_id"])
        yield item
