"""Read one persistent, Case-local role's authorized inputs and open requests."""

from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.host.history import delivered_requests


def load_context(tx, case_id, actor, roles, authorize, resolve, project):
    """Build one private model input using current authority, not the sender's receipts."""
    row = tx.instances(case_id)[actor]
    if not authorize(tx, case_id, actor, "invoke", row["capability"]):
        raise ContractViolation("POLICY_DENIED")
    relations = tx.relations(case_id)
    events = []
    pending = tx.pending(case_id, actor)
    owner, limits = tx.execution(case_id)
    batch = pending[:limits.get("inbox_capacity")]
    for sequence, event in batch:
        if "message_id" in event:
            message = tx.message(case_id, event["message_id"])
            if not authorize(tx, case_id, actor, "receive", message["sender"]):
                raise ContractViolation("POLICY_DENIED")
            refs = message["references"]
            message["references"] = []
            for ref in refs:
                try:
                    if resolve(tx, case_id, actor, ref) == ref:
                        message["references"].append(ref)
                except PermissionDenied:
                    continue
            if len(message["references"]) < len(refs):
                message["references_withheld"] = True
            events.append({"sequence": sequence, "message": message})
        else:
            events.append({"sequence": sequence, "system": event})
    known = delivered_requests(tx, case_id, actor)
    known.update(item["message"]["message_id"] for item in events if "message" in item)
    task = tx.get(case_id).task
    context = {
        "instance_handle": actor,
        "capability": row["capability"],
        "capabilities": [
            cap for cap in roles.ids() if authorize(tx, case_id, actor, "discover", cap)
        ],
        "owner": owner,
        "readable_devices": sorted(task.readable_devices),
        "excluded_fault_targets": sorted(task.excluded_fault_targets),
        "fault_attribution_note": "Attribution exclusions do not prohibit authorized comparison reads.",
        "inbound": [ref for ref, (_, callee) in relations.items() if callee == actor and ref in known],
        "outbound": [ref for ref, (caller, _) in relations.items() if caller == actor],
        "events": events,
        "backlog": len(pending) - len(batch),
        "workbench": project(tx, case_id, actor, tx.history(case_id, actor)) if project else {},
    }
    if actor == owner:
        context["task"] = task.question
    return context
