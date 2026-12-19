"""Admit cognition writes and audit committed sources during recovery."""

from functools import cache
from hashlib import sha256

from anthill.contracts.errors import ContractViolation
from anthill.contracts.references import ReferenceIssue, bind_delivered_version
from anthill.evidence.anchors import span_bytes
from anthill.host.history import (
    GENERAL,
    assigned_hypotheses,
    delivered_messages,
    delivery_receipt,
    material_delivered,
)
from anthill.host.policy import bind_topology, require_current_basis
from anthill.host.report_authority import current_reports
from anthill.reasoning.cognition import stage_cognition
from anthill.reasoning.graph import load_task_graph
from anthill.reasoning.proposals import Proposal, RecordClaims, ReviseHypothesis, compile_cognition, inline_sources, proposal_field
from anthill.reasoning.provenance import claim_ancestry
from anthill.reasoning.records import BoundRef, Producer
from anthill.topology.pool import Edge, content
from anthill.topology.versions import entity_ref, topology_ref, topology_version


def retract_relation(tx, case_id, actor, proposal):
    require_current_basis(tx, case_id, actor)
    state = load_task_graph(tx, case_id, actor)
    alias = proposal.relation_ref
    ref = state.relation_ids().get(alias)
    if ref not in material_delivered(tx, case_id, actor):
        raise ReferenceIssue("RELATION", "NOT_FOUND", "relation_ref", alias,
                             guidance=f"{alias} is not a delivered relation.")
    edge = next(r for r in state.relations if r.ref == ref)
    owner = edge.producer.instance_handle
    if owner != actor:
        role = edge.producer.role
        raise ReferenceIssue("RELATION", "OWNER_REQUIRED", "relation_ref", alias,
                             guidance=f"Only the originating {role} agent can retract {alias}. No change made.")
    changed = state.retract(ref, actor, proposal.reason)
    if changed:
        tx.record(case_id, kind="relation_retracted", task_id=state.task_id,
                  actor=actor, relation_ref=ref,
                  reason=proposal.reason, turn=tx.instances(case_id)[actor]["turn"])
    return {"status": "RETRACTED" if changed else "UNCHANGED", "relation_ref": alias,
            "active": False, "message": "Relation retracted." if changed else "Already retracted."}


def write_cognition(tx, case_id, actor, proposal: Proposal, *, snapshot, material):
    require_current_basis(tx, case_id, actor)
    return commit_cognition(
        tx, case_id, actor, proposal, material=material,
        topology_basis=lambda: snapshot(tx, case_id)[1].citation_basis(),
    )


def cognition_reference(error):
    return {
        "stage": "REFERENCE_VALIDATION", "field_path": error.field[:160],
        **({"reference": error.ref} if error.ref else {}),
        "message": error.guidance[:480], **{key: error.details[key] for key in (
            "allowed_fault_targets", "current_ref", "referenceable",
        ) if key in error.details},
    }


def cognition_rejection(feedback):
    errors = []
    for issue in feedback.get("detail") or ({"field_path": "$"},):
        field = issue.get("field_path") or "$"
        code = issue.get("code") or feedback["reason_code"]
        guidance = issue.get("next_step") or issue.get("message") or feedback.get("guidance") or (
            "Review the submitted fields and retry. Nothing from this batch was recorded."
        )
        if field.endswith(".reason") or issue.get("error_type") == "diagnosis_relation_reason_required":
            code, guidance = "RELATION_REASON_REQUIRED", "Explain why the finding supports or refutes the target."
        elif code.endswith("_STALE") and field in {"ref", "revise"}:
            code = "STALE_VERSION"
        elif code == "COGNITION_MATERIAL_NOT_DELIVERED":
            code = "SOURCE_UNAVAILABLE"
        errors.append({"field": field, "code": code, "guidance": guidance, **{
            key: issue[key] for key in ("allowed_fault_targets", "current_ref", "reference", "referenceable") if key in issue
        }})
    feedback["result"] = {
        "status": "REJECTED", "committed": False, "errors": errors,
        "message": "No changes from this call were recorded.",
    }


def _check_general_claims(proposal: RecordClaims):
    def deny_link(path):
        raise ReferenceIssue(
            "RELATION", "FORBIDDEN", path, "",
            guidance="Omit explicit and directional links. Use claims[].sources for grounds.",
        )

    if "relations" in proposal.model_fields_set:
        deny_link("relations")
    for i, claim in enumerate(proposal.claims):
        for field in ("supports", "refutes"):
            if field in claim.model_fields_set:
                deny_link(f"claims[{i}].{field}")
        if not claim.sources:
            raise ReferenceIssue(
                "CLAIM", "SOURCE_REQUIRED", f"claims[{i}].sources", "",
                guidance="Supply current delivered sources for each new or revised claim.",
            )


def _check_claim_sources(state, claims, material, topology_basis):
    # Staging has not published the graph yet. Follow exact versions through local:name.
    def structure_version(ref):
        row = topology_basis().get(ref)
        return topology_version(row) if row else None

    for i, claim in enumerate(claims):
        path = f"claims[{i}].sources"
        pin = BoundRef(ref=claim.ref, version=claim.version)
        ancestry = claim_ancestry(state, pin, structure_version, path, "")
        grounded = ancestry.evidence or any(topology_ref(r.source.ref) for r in ancestry.relations)
        if not grounded or any(material(e.ref) != e.version for e in ancestry.evidence):
            raise ReferenceIssue(
                "CLAIM", "SOURCE_UNAVAILABLE", path, "",
                guidance="Ground the claim in current Evidence or topology. "
                "Circular references alone cannot ground a finding.",
            )


def commit_cognition(tx, case_id, actor, proposal, *, material, topology_basis):
    capability = tx.instances(case_id)[actor]["capability"]
    general_claims = capability == GENERAL and isinstance(proposal, RecordClaims)
    if general_claims:
        _check_general_claims(proposal)
        topology_basis = cache(topology_basis)
    producer = Producer(role=capability, instance_handle=actor)
    state = load_task_graph(tx, case_id, actor)
    if state is None:
        raise ContractViolation("DIAGNOSTIC_TASK_REQUIRED")
    delivered = material_delivered(tx, case_id, actor)
    versions = {}
    for pin in delivered:
        ref, sep, version = pin.rpartition("@")
        if ref.startswith(("hyp:", "claim:")) and sep and version.isdecimal():
            versions.setdefault(ref, set()).add(int(version))

    def bind_version(ref, field, expected, kind):
        try:
            return bind_delivered_version(
                ref, field, current=expected, delivered=versions, request={}, kind=kind,
            )
        except ReferenceIssue as error:
            candidate = f"{ref.partition('@')[0]}@{expected}"
            if error.code.endswith("_STALE") and candidate in delivered:
                error.details["current_ref"] = candidate
            raise

    @cache
    def resolve_source(ref):
        return material(tx, case_id, ref)

    def bound(ref, field):
        pin = bind_topology(tx, case_id, actor, ref, delivered, field=field)
        if pin:
            key, _, version = pin.rpartition("@")
            basis = topology_basis().get(key)
            if not basis or topology_version(basis) != version:
                raise ReferenceIssue("STRUCTURE", "STALE", field, ref)
            return BoundRef(ref=key, version=version)
        pin = resolve_source(ref)
        if pin is None or pin not in delivered:
            raise ReferenceIssue(
                "COGNITION_MATERIAL", "NOT_DELIVERED", field, ref,
                guidance=(f"{ref} has not been delivered to this agent. Use inspect_evidence before citing it."
                          if pin and ref.startswith("E") else
                          f"{ref} is unavailable. Use a current, delivered source."),
                details={"referenceable": False},
            )
        return BoundRef(ref=ref, version=pin)

    def receipts(ref, field):
        if ref.startswith("E"):
            receipt = delivery_receipt(tx, case_id, actor, ref)
            if not receipt:
                raise ContractViolation("INVALID_CITATION_RECEIPT")
            return (receipt,)
        return ()

    turn = tx.instances(case_id)[actor]["turn"]
    owner, reply, finished = tx.turn(case_id, turn)
    if owner != actor or finished or not reply:
        raise ContractViolation("INACTIVE_COGNITION_CALL")
    index = len(tx.actions(case_id, turn))
    call_identity = reply["tool_calls"][index]["id"]
    data = compile_cognition(proposal)
    task = tx.get(case_id).task
    call = (turn, call_identity)
    previous = state.committed(call)
    prior = {ref: state.hypothesis(ref) for ref in state.hypothesis_refs}
    prior.update(state.claims)
    edges = state.relations
    reasons = {ref: state.explanation(ref, obj.version) for ref, obj in prior.items()
               if ref.startswith("hyp:")}
    try:
        commit = stage_cognition(
            state, data, producer=producer, tool_call=call,
            allowed_targets=task.allowed_fault_targets, resolve_material=bound,
            bind_version=bind_version, citation_receipts=receipts,
            assigned_hypotheses=assigned_hypotheses(tx, case_id, actor),
            inline_claim_sources=inline_sources(proposal),
        )
    except ReferenceIssue as error:
        error.field = proposal_field(proposal, error.field, error.ref)
        if (isinstance(proposal, RecordClaims) and error.field.startswith("relations[")
                and error.field.endswith((".source", ".target"))
                and sum(c.name == error.ref for c in proposal.claims) == 1):
            error.guidance = (
                f"{error.field} matches the local claim name '{error.ref}'. "
                f"Use 'local:{error.ref}' to reference that claim in this batch. "
                "No claims or relations were recorded."
            )
        raise
    if previous is None:
        if general_claims:
            _check_claim_sources(state, commit.claims, resolve_source, topology_basis)
        changed = (
            any(prior.get(row.ref) != row for row in (*commit.hypotheses, *commit.claims))
            or edges != state.relations
            or any(reasons.get(ref) != reason for ref, reason in commit.explanations.items())
        )
        relations_added = len(set(state.relations) - set(edges))
        tx.record(case_id, kind="cognition_committed", task_id=state.task_id,
                  changed=changed,
                  relations_added=relations_added, payload=commit.model_dump(mode="json"))
    else:
        event = next(e for e in tx.cognition_events(case_id, state.task_id)
                     if e["kind"] == "cognition_committed"
                     and (e["payload"]["invocation"], e["payload"]["tool_call_id"]) == call)
        changed, relations_added = event["changed"], event.get("relations_added", 0)
    receipt = {
        "status": "RECORDED" if changed else "UNCHANGED",
        **({"relations_added": relations_added} if commit.claims or commit.relations else {}),
        "hypotheses": [f"{h.ref}@{h.version}" for h in commit.hypotheses],
        "claims": [f"{claim.ref}@{claim.version}" for claim in commit.claims],
    }
    if not changed:
        receipt.update(relations_added=0, message="Already recorded. No new knowledge was created.")
    if isinstance(proposal, ReviseHypothesis):
        [current] = receipt["hypotheses"]
        [row] = commit.hypotheses
        previous_pin = f"{row.ref}@{prior[row.ref].version}"
        confirmed = dict(delivered_messages(tx, case_id, actor))
        structure = topology_basis() if any(topology_ref(e.source.ref) for e in state.relations) else {}
        reviews = current_reports(
            tx, case_id, actor, state,
            topology_version=lambda ref: topology_version(structure[ref]) if ref in structure else None,
        )
        receipt.update(
            previous=previous_pin, current=current, relations_added=relations_added,
            applicable_reports=[mid for mid, pin in reviews
                                if pin == current and pin in confirmed.get(mid, ())],
            message=(f"{current} recorded. Reports bound to {previous_pin} do not transfer."
                     if current != previous_pin else f"{current} retained. No new version was created."),
        )
    if any(edge.ref in state.retracted for edge in commit.relations):
        receipt["message"] = "Previously retracted links remain inactive. " + receipt.get("message", "")
    return receipt


def recover_cognition(tx, case_id):
    """Audit original references without applying today's epochs or read grants."""

    events = tx.diagnosis_events(case_id)
    parties = tx.instances(case_id)
    agents = {row["task_id"]: actor for actor, row in parties.items() if row["task_id"]}
    for event in events:
        if event["kind"] not in {"cognition_committed", "relation_retracted"}:
            continue
        if event.get("task_id") not in agents:
            raise ContractViolation("COGNITION_PRODUCER_MISMATCH")
        if event["kind"] == "relation_retracted":
            continue
        commit = event["payload"]
        actor = commit["producer"]["instance_handle"]
        try:
            turn_actor, reply, _ = tx.turn(case_id, commit["invocation"])
        except KeyError:
            raise ContractViolation("COGNITION_CALL_MISSING") from None
        if turn_actor != actor or not reply or not any(
            call["id"] == commit["tool_call_id"] for call in reply["tool_calls"]
        ):
            raise ContractViolation("COGNITION_CALL_MISMATCH")
    states = {}
    for task_id, agent in agents.items():
        state = load_task_graph(tx, case_id, agent)
        _audit_sources(tx, case_id, state)
        states[task_id] = state
    return states


def _audit_sources(tx, case_id, state):
    for edge in state.relations:
        ref, version = edge.source.ref, edge.source.version
        if ref.startswith("claim:"):
            continue
        pin = ref if ref.startswith("E") else f"{ref}@{version}"
        if pin not in material_delivered(tx, case_id, edge.producer.instance_handle):
            raise ContractViolation("COGNITION_MATERIAL_NOT_DELIVERED")
        if topology_ref(ref):
            entity = tx.topology_at(case_id, pin)
            valid = (entity and entity_ref("edge" if isinstance(entity, Edge) else "node", entity.id) == ref
                     and topology_version(content(entity)) == version)
        else:
            span = tx.span(case_id, ref)
            row = tx.observation(case_id, span.observation_id) if span else None
            raw = next((r for r in row.raw_output_refs if r.stream == "stdout"
                        and r.digest == span.blob_digest), None) if row else None
            valid = (raw and ref == version and delivery_receipt(tx, case_id, edge.producer.instance_handle, ref) in edge.citation_receipt_ids
                     and span.end_byte <= raw.captured_bytes)
            if valid:
                data = span_bytes(tx.raw_outputs(case_id), raw, span)
                valid = sha256(data).hexdigest() == span.slice_digest
        if not valid:
            raise ContractViolation("COGNITION_SOURCE_CORRUPT")
