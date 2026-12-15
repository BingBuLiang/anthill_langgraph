"""Per-role interaction facts backed by the existing turn, event and message journal."""

from hashlib import sha256
from json import dumps, loads

from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.evidence.coverage import range_gaps
from anthill.evidence.tools import (
    OBSERVATION_READ_ACTIONS,
    OBSERVATION_SEARCH_ACTIONS,
)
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
        if not ref.startswith("E") or ref in event.get("raw_spans", ())
    } | {
        pin for _, pins in delivered_messages(tx, case_id, actor) for pin in pins
        if pin.startswith(("claim:", "hyp:", "topology:"))
    }


def source_only_refs(pins, received):
    """Only annotate already visible citations. This confers no authority or receipt."""
    return [pin for pin in pins if pin.startswith("E") and pin not in received]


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


def _confirmed_material(tx, case_id, projection, materials):
    """Archive only exact delivered topology rows and mark actually present raw text."""
    candidates = [event.get("result") for event in projection.get("feedback", ())]
    for item in projection.get("native_history", ()):
        if item["role"] == "tool":
            candidates.append(loads(item["content"]).get("result"))
    pending = {ref for ref in materials if ref.startswith("topology:")}
    if pending:
        for row in tx.diagnosis_events(case_id):
            if row["kind"] == "topology_archived":
                pending.difference_update(row["entities"])
    if pending:
        entities = {}
        for view in [projection.get("topology", {}), *candidates]:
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
        if pin not in materials or pin in spans or not pin.startswith("E"):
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
        and all(isinstance(ref, str) and ref in context["projection"].get("material_refs", ())
                for ref in materials)
    ):
        return False
    notices = {item["result_ref"] for item in context["projection"].get("diagnostic_coverage", ())}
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
        raw = _confirmed_material(tx, case_id, context["projection"], set(materials))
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


def source_revision(tx, case_id):
    return {
        "case": tx.get(case_id).revision,
        "topology": topology_version(tx.topology(case_id).model_dump(mode="json")),
    }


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


def delivery_receipt(tx, case_id: str, actor: str, pin: str) -> str | None:
    """The first confirmed raw delivery is stable for all subsequent uses by this actor."""
    return next((
        row["turn"] for _, row in tx.actor_events(case_id, actor)
        if row["kind"] == "material_delivered" and pin in row.get("raw_spans", ())
    ), None)
