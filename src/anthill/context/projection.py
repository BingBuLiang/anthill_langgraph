"""Single temporary Case projection. Full v2 windowing and view selection are pending."""

from hashlib import sha256
from json import dumps

from anthill.case.records import current_epochs
from anthill.communication.messages import (
    GENERAL,
    VERIFIER,
    assigned_targets,
    delivered_requests,
    formal_request,
)
from anthill.context.cognition import diagnosis_context, project_knowledge
from anthill.context.feedback import repetition_feedback, topology_discovery_feedback
from anthill.context.history import project_message
from anthill.context.observation import observation_index
from anthill.contracts.errors import ContractViolation, DomainError, PermissionDenied
from anthill.evidence.sources import evidence_source
from anthill.host.history import SCOPING, material_delivered, source_only_refs, source_revision
from anthill.reasoning.graph import EpistemicState, resolve_target


def load_context(tx, case_id: str, actor: str, roles, authorize, resolve, project) -> dict:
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
            message = project_message(
                tx, case_id, message, lambda ref: resolve(tx, case_id, actor, ref), resolve,
            )
            events.append({"sequence": sequence, "message": message})
        else:
            events.append({"sequence": sequence, "system": event})
    known = delivered_requests(tx, case_id, actor)
    known.update(item["message"]["message_id"] for item in events if "message" in item)
    task = tx.get(case_id).task
    is_scoping = row["capability"] == SCOPING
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
        "projection": project(tx, case_id, actor, history, events=events) if project else {},
    }
    if row["capability"] == GENERAL:
        context["reported_symptoms"] = {
            item.symptom_id: item.description for item in task.goal.symptoms
        }
        if task.output_spec:
            context["requested_output"] = task.output_spec.model_dump(mode="json", exclude_defaults=True)
    if "skill_catalog" in context["projection"]:
        context["skill_catalog"] = context["projection"].pop("skill_catalog")
    # Mark visible provenance on this wire without changing the authoritative message.
    if events:
        received = material_delivered(tx, case_id, actor) | set(context["projection"].get("material_refs", ()))
        for item in events:
            if message := item.get("message"):
                indirect = source_only_refs(message["references"], received)
                for review in message.get("reviews", ()):
                    indirect.extend(source_only_refs(review["references"], received))
                indirect = list(dict.fromkeys(indirect))
                if indirect:
                    item["source_only_refs"] = indirect
    source = context["projection"].get("source_revision")
    journal = tx.diagnosis_events(case_id) if is_scoping or source else ()
    if is_scoping and (notice := topology_discovery_feedback(journal, actor)):
        context["investigation_feedback"] = notice
    if source:
        feedback = repetition_feedback(
            history, journal=journal, actor=actor,
            execution=source["execution"],
        )
        if feedback:
            context["repetition_feedback"] = feedback
    return context


def project_context(tx, case_id: str, actor: str, history, *, events, snapshot, project_history,
                    material, skills, roles, epochs) -> dict:
    """Read existing stores and return only references eligible for wire confirmation."""
    case, selection, observations = snapshot(tx, case_id)
    role = tx.instances(case_id)[actor]["capability"]
    structure = selection.citation_basis()
    output, refs = project_history(tx, case_id, actor, history, structure)
    revision = source_revision(tx, case_id)
    execution = (tx.execution(case_id)[0], case.task.revision, current_epochs(tx, case_id).model_dump())
    revision["execution"] = sha256(dumps(execution).encode()).hexdigest()
    output["source_revision"] = revision
    if "load_skill" in roles.get(role).tool_tags:
        output["skill_catalog"] = skills.catalog()
    if role not in {SCOPING, GENERAL, VERIFIER}:
        output["material_refs"] = sorted(refs)
        return output

    verification = role == VERIFIER
    output["observation_summary"] = observation_index(observations, actor=actor, verification=verification)
    delivered = material_delivered(tx, case_id, actor)
    state = EpistemicState.from_events(case_id, tx.diagnosis_events(case_id))
    targets = assigned_targets(tx, case_id, actor) if verification else set()
    if verification:
        requests = tx.relations(case_id)
        for event in events:
            message = event.get("message", {})
            rid = message.get("message_id")
            if (rid in requests and requests[rid][1] == actor
                    and formal_request(tx, case_id, rid)):
                targets.update(message.get("targets", ()))

    def can_view(pin):
        if pin.startswith("E"):
            return pin in delivered and material(tx, case_id, pin) == pin
        if not verification:
            return True
        return pin in targets or pin in delivered or pin.startswith("rel:")

    def evidence_index(pin):
        try:
            return evidence_source(tx, case_id, pin, epochs=epochs)
        except (DomainError, KeyError):
            return None

    # A stale assignment never grants access to the replacement version.
    current = set()
    for pin in targets:
        key = pin.rpartition("@")[0]
        row = state.hypothesis(key) or state.claims.get(key)
        if row and pin == f"{key}@{row.version}":
            current.add(pin)
    view = project_knowledge(
        role, topology=selection, state=state, can_view=can_view, targets=current,
        evidence_index=evidence_index,
    )
    output.update(view)
    if targets - current:
        output["unavailable_targets"] = sorted(targets - current)
    graph = output.get("cognition", {})
    graph_pins = {node["version_ref"] for node in graph.get("nodes", ())}
    refs.update(graph_pins)
    refs.update(edge["ref"] for edge in graph.get("relations", ()))
    if role == GENERAL:
        diagnostic = diagnosis_context(tx, case, actor, structure, state=state, graph_pins=graph_pins)
        output.update(diagnostic)
        refs.update(row["result_ref"] for row in diagnostic.get("diagnostic_coverage", ()))
    # Additional visible spans are locators only and never grant another actor a receipt.
    index = output.setdefault("evidence_index", [])
    indexed = {item["version_ref"] for item in index}
    for pin in sorted(delivered | refs):
        if pin.startswith("E") and pin not in indexed and material(tx, case_id, pin) == pin:
            span = tx.span(case_id, pin)
            index.append({"version_ref": pin, "observation_id": span.observation_id,
                          "stream": span.stream, "byte_range": [span.start_byte, span.end_byte]})
    output["material_refs"] = sorted(refs)
    return output


def validate_projection(tx, case_id, actor, owner, context, resolve, authorize, project):
    pending = dict(tx.pending(case_id, actor))
    for item in context["events"]:
        if item["sequence"] not in pending:
            raise PermissionDenied("MODEL_INPUT_CHANGED")
        if message := item.get("message"):
            stored = tx.message(case_id, pending[item["sequence"]]["message_id"])
            expected = project_message(
                tx, case_id, stored, lambda ref: resolve(tx, case_id, actor, ref), resolve,
            )
            if expected != message:
                raise PermissionDenied("MODEL_INPUT_REPORT_CHANGED" if "reviews" in stored
                                       else "MODEL_INPUT_REFERENCE_CHANGED")
            if not authorize(tx, case_id, actor, "receive", message["sender"]):
                raise PermissionDenied("MODEL_INPUT_POLICY_CHANGED")
    if context["owner"] != owner or any(
        not authorize(tx, case_id, actor, "discover", role) for role in context["capabilities"]
    ):
        raise PermissionDenied("MODEL_INPUT_VIEW_CHANGED")
    projection = context["projection"]
    if project:
        current = project(tx, case_id, actor, tx.history(case_id, actor), events=context["events"])
        if current.pop("skill_catalog", None) != context.get("skill_catalog"):
            raise PermissionDenied("MODEL_INPUT_SKILLS_CHANGED")
        if current != projection:
            raise PermissionDenied("MODEL_INPUT_VIEW_CHANGED")
    for pin in projection.get("material_refs", ()):
        if pin.startswith("E"):
            try:
                evidence_source(tx, case_id, pin)
            except DomainError as exc:
                raise PermissionDenied("MODEL_INPUT_EVIDENCE_CHANGED") from exc
        elif pin.startswith(("hyp:", "claim:")) and resolve_target(tx, case_id, pin) != pin:
            raise PermissionDenied("MODEL_INPUT_TARGET_UNAVAILABLE")
