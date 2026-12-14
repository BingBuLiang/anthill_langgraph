"""Per-role interaction facts backed by the existing turn, event and message journal."""

from hashlib import sha256
from json import dumps, loads

from anthill.communication.messages import PARAMETERS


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


def previous_structural_rejections(history):
    """Read rejected items from the latest prior assertion batch in this role's history."""
    for reply, events in reversed(history):
        for call, event in reversed(list(zip(reply.get("tool_calls", ()), events))):
            if event["name"] != "assert_structure":
                continue
            result = event.get("result") or {}
            rows = result.get("assertions", ())
            if not isinstance(rows, list):
                return set()
            proposals = loads(call["function"]["arguments"]).get("assertions", ())
            return {dumps(proposal, sort_keys=True) for proposal, row in zip(proposals, rows)
                    if row["outcome"] not in {"WRITTEN", "ALREADY_EXISTS"}}
    return set()


def repetition_feedback(history, basis, previous_basis, *, role, is_owner, has_request):
    """Compare consecutive actions or whole no-progress batches under an unchanged basis."""
    recent = []
    for reply, events in reversed(history):
        calls = reply.get("tool_calls", ())
        if len(calls) != len(events):
            break  # The result of an interrupted call is unknown.
        recent.extend(reversed(tuple(zip(calls, events, strict=True))))
        if len(recent) >= 3:
            break
    if len(recent) < 3:
        return None
    recent = recent[:3]
    checked = {row["turn"] for _, row in recent}
    if any(previous_basis(turn) != basis for turn in checked):
        return None

    def fingerprint(call, action):
        fn = call["function"]
        name = fn["name"]
        if name != action["name"]:
            return None
        # Accepted messages are distinct deliveries, even with identical content.
        if name in PARAMETERS and action["outcome"] not in {"REJECTED", "FAILED"}:
            return None
        try:
            args = loads(fn["arguments"])
        except (TypeError, ValueError):
            # Repeating the identical malformed request is still a repeat.
            args = fn["arguments"]
        if isinstance(args, dict):
            if name in {"read_cli", "read_network"}:
                args = {key: value for key, value in args.items() if key not in {"purpose", "refresh_reason"}}
            if name in {"restore_evidence", "search_evidence", "query_topology", "recall"}:
                args = {key: value for key, value in args.items() if value is not None}
                if name in {"restore_evidence", "search_evidence"} and args.get("stream") == "stdout":
                    args.pop("stream")
                if name == "restore_evidence":
                    for key in ("before", "after"):
                        if args.get(key) == 0:
                            args.pop(key)
        result = action.get("result")
        if name == "restore_evidence" and isinstance(result, dict) and result.get("material_ref"):
            # A replay and ALREADY_VISIBLE are the same version/range, not new evidence.
            result = tuple(result.get(key) for key in (
                "material_ref", "observation_id", "stream", "start_byte", "end_byte",
            ))
        elif isinstance(result, dict):
            incidental = {"reused", "reused_result", "_archive_stamp", "retry_guidance"}
            if name in {"read_cli", "read_network"}:
                incidental.update({"request", "adapter_calls", "physical_reads"})
                if result.get("material_ref"):
                    incidental.update({"raw_delivery", "text", "_archive_digest"})
            result = {key: value for key, value in result.items() if key not in incidental}
        return name, dumps(args, sort_keys=True), dumps(
            (action["outcome"], action.get("reason_code"), action.get("detail"), result), sort_keys=True,
        )

    def failed(event):
        result = event.get("result")
        return event["outcome"] in {"REJECTED", "FAILED"} or (
            event["outcome"] == "EXECUTED" and isinstance(result, dict)
            and result.get("status") in {"REJECTED", "FAILED", "READ_FAILED"}
        )

    def already_visible(event):
        result = event.get("result")
        if event["outcome"] != "EXECUTED" or not isinstance(result, dict) or not result.get("material_ref"):
            return False
        if event["name"] == "restore_evidence":
            return result.get("status") == "ALREADY_VISIBLE"
        return (
            event["name"] in {"read_cli", "read_network"} and result.get("status") == "SUCCEEDED"
            and result.get("reused") is True and result.get("physical_reads") == 0
            and result.get("raw_delivery") == "ALREADY_VISIBLE" and bool(result.get("observation_id"))
        )

    # A different ordering of independent cache hits is not progress. Keep
    # order for batches containing failures, and preserve duplicate counts.
    batch = ()
    streak = 0
    for reply, events in reversed(history[-5:]):
        calls = reply.get("tool_calls", ())
        if len(events) < 2 or len(calls) != len(events):
            break
        cached = all(map(already_visible, events))
        rejected = all(map(failed, events))
        if not cached and not all(already_visible(e) or failed(e) for e in events):
            break
        turn = events[0]["turn"]
        if turn not in checked and previous_basis(turn) != basis:
            break
        keys = tuple(fingerprint(c, e) for c, e in zip(calls, events, strict=True))
        if None in keys:
            break
        if cached:
            keys = tuple(sorted(keys))
        if batch and keys != batch:
            break
        if not streak:
            latest_cached, latest_rejected = cached, rejected
        batch = keys
        streak += 1
    if streak >= 3:
        if latest_cached:
            reason = f"The same batch reused already-visible evidence in each of the last {streak} turns."
            advice = ("Change your action. Use the observations already visible; choose a different authorized "
                      "source or query for an unresolved question instead of reading the same evidence again.")
        elif latest_rejected:
            reason = f"The same tool batch failed in each of the last {streak} turns."
            advice = "Change your action. Correct the failed calls or choose a different authorized source."
        else:
            reason = f"The same batch failed or reused already-visible evidence for {streak} turns."
            advice = "Change your action. Correct the failed calls and reuse visible evidence without rereading it."
        if streak == 5 and role == "diagnosis.scoping" and (is_owner or has_request):
            action = "HANDOFF to General Diagnosis" if is_owner else "REPORT to the requester"
            advice += (f" If you cannot resolve the remaining gaps, consider {action}. "
                       "Preserve your findings, supporting evidence references and unresolved questions.")
        return {
            "kind": "REPEATED_TOOL_BATCH", "tools": [event["name"] for event in history[-1][1]],
            "consecutive_count": streak, "last_tool_call_id": recent[0][0]["id"],
            "last_tool_call_ids": [call["id"] for call in history[-1][0]["tool_calls"]],
            "reason": reason,
            "guidance": advice,
        }

    key = fingerprint(*recent[0])
    if key is None or any(fingerprint(call, event) != key for call, event in recent[1:]):
        return None
    call, event = recent[0]
    advice = {
        "restore_evidence": "Use the text already delivered, select a different missing range, or locate another source.",
        "inspect_evidence": "Use the existing fact; if a different fact is needed, select its exact evidence reference.",
        "query_topology": "Change the query or gather a different authorized observation. An empty result is not proof of absence.",
    }.get(key[0], "Use the existing result, change the input or source, or pursue a different action.")
    if key[0] in {"finish", "propose_result"} and event.get("detail") and event["detail"][0].get("next_step"):
        advice = event["detail"][0]["next_step"]
    elif key[0] == "finish" and event.get("reason_code") == "CTBENCH_ANSWER_FIELDS":
        advice = ("Correct the indicated anchor field with propose_result and cite the new Result. "
                  "Repeating FINISH or editing only its content does not change the anchor.")
    elif key[0] in PARAMETERS:
        advice = "Check the recorded failure and correct the call before retrying, or choose a different action."
    elif event["outcome"] in {"REJECTED", "FAILED"}:
        advice = "Address the recorded rejection or error before retrying. " + advice
    if role == "diagnosis.scoping":
        if is_owner:
            advice += " If the network context is sufficient for GDA to begin diagnosis, consider HANDOFF."
        elif has_request:
            advice += " If the delegated question can be answered or its limits explained, consider REPORT."
    return {
        "kind": "REPEATED_TOOL_ACTION", "tool": key[0], "consecutive_count": 3,
        "last_tool_call_id": call["id"],
        "reason": "Three consecutive calls had the same substantive arguments and outcome; no new result.",
        "guidance": advice,
    }


def _confirmed_raw_spans(tx, case_id, workbench, materials):
    """Mark only exact raw text actually present on this turn, not citation-only pins."""
    candidates = [event.get("result") for event in workbench.get("feedback", ())]
    candidates.extend(workbench.get("evidence_working_set", ()))
    for item in workbench.get("native_history", ()):
        if item["role"] == "tool":
            candidates.append(loads(item["content"]).get("result"))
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
    receipts = set(confirmed)
    tx.confirm(case_id, actor, turn, receipts)
    if selected:
        references = {
            str(e["sequence"]): e["message"]["references"] for e in context["events"]
            if e["sequence"] in receipts and "message" in e
        }
        tx.record(case_id, kind="delivery", turn=turn, actor=actor,
                  confirmed=sorted(receipts), references=references)
    if materials:
        raw = _confirmed_raw_spans(tx, case_id, context["workbench"], set(materials))
        tx.record(case_id, kind="material_delivered", actor=actor, turn=turn, refs=list(materials),
                  **({"raw_spans": raw} if raw else {}))
    return True


def record_reply(tx, case_id, actor, turn, message):
    """The reply lives only in model_turns; this marker fixes its position in the journal."""
    tx.save_reply(case_id, turn, message)
    tx.record(case_id, kind="response", actor=actor, turn=turn,
              outcome="ACTIONS" if message.get("tool_calls") else "NO_ACTION")


def read(tx, case_id, actor):
    """Read this role's ordered execution history, not a projection or a transferable grant."""
    inbox = dict(tx.confirmed(case_id, actor))
    for sequence, event in tx.actor_events(case_id, actor):
        item = dict(event, sequence=sequence)
        if event["kind"] == "response":
            _, item["message"], _ = tx.turn(case_id, event["turn"])
        elif event["kind"] == "action":
            _, reply, _ = tx.turn(case_id, event["turn"])
            item["call"] = reply["tool_calls"][event["ordinal"]]
        elif event["kind"] == "delivery":
            received = []
            for seq in event["confirmed"]:
                notice = inbox[seq]
                if "message_id" in notice:
                    msg = tx.message(case_id, notice["message_id"])
                    msg["references"] = event["references"][str(seq)]
                    received.append(msg)
                else:
                    received.append(notice)
            item["received"] = received
        elif "message_id" in event:
            item["message"] = tx.message(case_id, event["message_id"])
        yield item
