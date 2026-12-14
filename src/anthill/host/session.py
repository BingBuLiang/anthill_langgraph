"""Read one persistent, Case-local role's authorized inputs and open requests."""

from hashlib import sha256
from json import dumps

from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.evidence.decision_basis import evidence_version
from anthill.evidence.epochs import current_epochs
from anthill.host.history import delivered_requests, material_delivered, repetition_feedback, source_only_refs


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
    history = tx.history(case_id, actor) if project else ()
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
        "workbench": project(tx, case_id, actor, history) if project else {},
    }
    # Mark visible provenance on this wire without changing the authoritative message.
    if events:
        received = material_delivered(tx, case_id, actor) | set(context["workbench"].get("material_refs", ()))
        for item in events:
            if message := item.get("message"):
                indirect = source_only_refs(message["references"], received)
                if indirect:
                    item["source_only_refs"] = indirect
    if actor == owner:
        context["task"] = task.question
    if source := context["workbench"].get("source_revision"):
        scope = sorted(ref for ref, (_, callee) in relations.items() if callee == actor)
        # Keep exact open-request scope in the comparison without disclosing hidden inbox IDs.
        snapshot = (owner, scope, task.revision,
                    evidence_version(current_epochs(tx, case_id), tx.evidence(case_id)))
        source["repetition"] = sha256(dumps(snapshot).encode()).hexdigest()

        def previous_basis(turn):
            try:
                return tx.invocation(case_id, turn).get("basis")
            except KeyError:
                return None

        feedback = repetition_feedback(
            history, source, previous_basis, role=row["capability"],
            is_owner=actor == owner, has_request=bool(context["inbound"]),
        )
        if feedback:
            context["repetition_feedback"] = feedback
    return context
