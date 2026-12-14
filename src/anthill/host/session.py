"""Read one persistent, Case-local role's authorized inputs and open requests."""

from hashlib import sha256
from json import dumps

from anthill.contracts.errors import ContractViolation
from anthill.evidence.epochs import current_epochs
from anthill.host.decision_sources import source_is_current
from anthill.host.history import (
    SCOPING, delivered_requests, material_delivered, repetition_feedback, source_only_refs,
    topology_discovery_feedback, visible_message,
)
from anthill.host.report_authority import VERIFIER


def project_message(tx, case_id, message, pin, resolve):
    """Apply the same disclosure check on first send, transport validation and recall."""
    basis = {}
    if "reviews" in message:
        basis = tx.message(case_id, message["message_id"], include_basis=True)["claim_basis"]

    def citation(ref):
        if ref.startswith("claim:"):
            proof = basis.get(ref)
            if not proof or any(not source_is_current(tx, case_id, source) for source in proof["evidence"]):
                return None
        return resolve(tx, case_id, message["sender"], ref)

    return visible_message(message, pin, citation=citation)


def load_context(tx, case_id, actor, roles, authorize, resolve, project, *, closing=False):
    """Build one private model input using current authority, not the sender's receipts."""
    row = tx.instances(case_id)[actor]
    if not authorize(tx, case_id, actor, "invoke", row["capability"]):
        raise ContractViolation("POLICY_DENIED")
    relations = tx.relations(case_id)
    events = []
    pending = tx.pending(case_id, actor)
    owner, limits = tx.execution(case_id)
    if closing:
        def priority(item):
            event = item[1]
            if "message_id" not in event:
                return 1
            message = tx.message(case_id, event["message_id"])
            return not (
                message["primitive"] == "REQUEST" and message.get("targets")
                if actor == VERIFIER else
                message["primitive"] == "REPORT" and message["sender"] == VERIFIER
            )

        pending.sort(key=priority)
    batch = pending[:limits.get("inbox_capacity")]
    for sequence, event in batch:
        if "message_id" in event:
            message = tx.message(case_id, event["message_id"])
            if not authorize(tx, case_id, actor, "receive", message["sender"]):
                raise ContractViolation("POLICY_DENIED")
            message = project_message(
                tx, case_id, message, lambda ref: resolve(tx, case_id, actor, ref), resolve,
            )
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
        "task": task.question,
        "readable_devices": sorted(task.readable_devices),
        "excluded_fault_targets": sorted(task.excluded_fault_targets),
        "fault_attribution_note": "Attribution exclusions do not prohibit authorized comparison reads.",
        "inbound": [ref for ref, (_, callee) in relations.items() if callee == actor and ref in known],
        "outbound": [ref for ref, (caller, _) in relations.items() if caller == actor],
        "events": events,
        "backlog": len(pending) - len(batch),
        "workbench": project(tx, case_id, actor, history) if project else {},
    }
    if "skill_catalog" in context["workbench"]:
        context["skill_catalog"] = context["workbench"].pop("skill_catalog")
    # Mark visible provenance on this wire without changing the authoritative message.
    if events:
        received = material_delivered(tx, case_id, actor) | set(context["workbench"].get("material_refs", ()))
        for item in events:
            if message := item.get("message"):
                indirect = source_only_refs(message["references"], received)
                for review in message.get("reviews", ()):
                    indirect.extend(source_only_refs(review["references"], received))
                indirect = list(dict.fromkeys(indirect))
                if indirect:
                    item["source_only_refs"] = indirect
    source = context["workbench"].get("source_revision")
    is_scoping = row["capability"] == SCOPING
    journal = tx.diagnosis_events(case_id) if is_scoping or source else ()
    if is_scoping and (notice := topology_discovery_feedback(journal, actor)):
        context["investigation_feedback"] = notice
    if source:
        snapshot = (owner, task.revision, current_epochs(tx, case_id).model_dump())
        source["execution"] = sha256(dumps(snapshot).encode()).hexdigest()
        feedback = repetition_feedback(
            history, journal=journal, actor=actor,
            execution=source["execution"],
        )
        if feedback:
            context["repetition_feedback"] = feedback
    return context
