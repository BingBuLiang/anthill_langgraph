"""Per-role interaction facts backed by the existing turn, event and message journal."""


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
        tx.record(case_id, kind="material_delivered", actor=actor, turn=turn, refs=list(materials))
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
