"""Instance-only projections. Messages and committed task relations stay in SQLite."""

from anthill.contracts.errors import ContractViolation


def load_context(tx, case_id, actor, roles, authorize, resolve, project):
    """Build one private model input using current authority, not the sender's receipts."""
    row = tx.instances(case_id)[actor]
    if not authorize(tx, case_id, actor, "invoke", row["capability"]):
        raise ContractViolation("POLICY_DENIED")
    relations = tx.relations(case_id)
    inbound = next((ref for ref, (_, callee) in relations.items() if callee == actor), None)
    events = []
    pending = tx.pending(case_id, actor)
    for sequence, event in pending:
        if "message_id" in event:
            message = tx.message(case_id, event["message_id"])
            if not authorize(tx, case_id, actor, "receive", message["sender"]):
                raise ContractViolation("POLICY_DENIED")
            refs = message["references"]
            message["references"] = [ref for ref in refs if resolve(tx, case_id, actor, ref) == ref]
            if len(message["references"]) < len(refs):
                message["references_withheld"] = True
            events.append({"sequence": sequence, "message": message})
        else:
            events.append({"sequence": sequence, "system": event})
    context = {
        "instance_handle": actor,
        "capability": row["capability"],
        "capabilities": [
            cap for cap in roles.ids() if authorize(tx, case_id, actor, "discover", cap)
        ],
        "inbound": inbound,
        "outbound": [ref for ref, (caller, _) in relations.items() if caller == actor],
        "events": events,
        "workbench": project(tx, case_id, actor, tx.history(case_id, actor)),
    }
    if not inbound:
        context["task"] = tx.get(case_id).task.question
    return context
