"""Instance-only projections. Messages and committed task relations stay in SQLite."""

from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.host.dispatch import lineage


def active_instances(tx, case_id, viewer, authorize):
    """Only current handles, capability names and independently disclosable task descriptions."""
    instances, relations = tx.instances(case_id), tx.relations(case_id)
    inbound = {callee: ref for ref, (_, callee) in relations.items()}
    owner, _ = tx.execution(case_id)
    found = []
    for handle, row in instances.items():
        if handle == viewer or lineage(owner, instances, relations, handle) is None:
            continue
        if not authorize(tx, case_id, viewer, "discover_instance", handle):
            continue
        item = {"instance_handle": handle, "capability": row["capability"]}
        if authorize(tx, case_id, viewer, "describe_task", handle):
            if handle == owner:
                item["task"] = tx.get(case_id).task.question
            elif handle in inbound:
                item["task"] = tx.message(case_id, inbound[handle])["content"]
        found.append(item)
    return found


def load_context(tx, case_id, actor, roles, authorize, resolve, project):
    """Build one private model input using current authority, not the sender's receipts."""
    row = tx.instances(case_id)[actor]
    if not authorize(tx, case_id, actor, "invoke", row["capability"]):
        raise ContractViolation("POLICY_DENIED")
    relations = tx.relations(case_id)
    inbound = next((ref for ref, (_, callee) in relations.items() if callee == actor), None)
    events = []
    pending = tx.pending(case_id, actor)
    _, limits = tx.execution(case_id)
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
    context = {
        "instance_handle": actor,
        "capability": row["capability"],
        "capabilities": [
            cap for cap in roles.ids() if authorize(tx, case_id, actor, "discover", cap)
        ],
        "inbound": inbound,
        "outbound": [ref for ref, (caller, _) in relations.items() if caller == actor],
        "events": events,
        "backlog": len(pending) - len(batch),
        "active": active_instances(tx, case_id, actor, authorize),
        "workbench": project(tx, case_id, actor, tx.history(case_id, actor)) if project else {},
    }
    if not inbound:
        context["task"] = tx.get(case_id).task.question
    else:
        original = tx.message(case_id, inbound)
        if original["receiver"] != actor and authorize(tx, case_id, actor, "describe_task", actor):
            context["task"] = original["content"]
    return context
