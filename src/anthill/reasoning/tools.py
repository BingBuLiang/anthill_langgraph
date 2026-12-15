"""Admit cognition writes and audit committed sources during recovery."""

from hashlib import sha256

from anthill.communication.messages import assigned_targets
from anthill.contracts.errors import ContractViolation
from anthill.contracts.references import ReferenceIssue, bind_delivered_version
from anthill.host.history import delivery_receipt, material_delivered
from anthill.host.policy import require_current_basis
from anthill.reasoning.cognition import stage_cognition
from anthill.reasoning.graph import EpistemicState
from anthill.reasoning.proposals import Proposal, compile_cognition, inline_sources, proposal_field
from anthill.reasoning.records import BoundRef, Producer
from anthill.topology.pool import Edge, content
from anthill.topology.versions import entity_ref, topology_ref, topology_version


def write_cognition(tx, case_id, actor, proposal: Proposal, *, snapshot, material):
    require_current_basis(tx, case_id, actor)
    return commit_cognition(
        tx, case_id, actor, proposal, material=material,
        topology_basis=lambda: snapshot(tx, case_id)[1].citation_basis(),
    )


def cognition_reference(error):
    return {
        "stage": "REFERENCE_VALIDATION", "field_path": error.field[:160],
        "message": error.guidance[:480], **{key: error.details[key] for key in (
            "allowed_fault_targets", "current_ref",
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
            key: issue[key] for key in ("allowed_fault_targets", "current_ref") if key in issue
        }})
    feedback["result"] = {"status": "REJECTED", "committed": False, "errors": errors}


def commit_cognition(tx, case_id, actor, proposal, *, material, topology_basis):
    capability = tx.instances(case_id)[actor]["capability"]
    producer = Producer(role=capability, instance_handle=actor)
    events = tx.diagnosis_events(case_id)
    state = EpistemicState.from_events(case_id, events)
    delivered = material_delivered(tx, case_id, actor)
    targets = {
        root: int(version)
        for pin in assigned_targets(tx, case_id, actor)
        for root, _, version in (pin.rpartition("@"),)
        if root.startswith("hyp:") and version.isdecimal()
    }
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

    def bound(ref, field):
        actual = ref
        key = actual.rsplit("@", 1)[0]
        if topology_ref(key):
            basis = topology_basis().get(key)
            pin = f"{key}@{topology_version(basis)}" if basis else None
            if "@" in actual and pin != actual:
                raise ReferenceIssue("STRUCTURE", "STALE", field, ref)
        else:
            pin = material(tx, case_id, actual)
        if "@" not in actual and len([v for v in delivered if v.startswith(key + "@")]) > 1:
            raise ReferenceIssue(
                "COGNITION_MATERIAL", "AMBIGUOUS", field, ref,
                guidance="Use an exact version of the material already delivered to you.",
            )
        if pin is None or pin not in delivered:
            raise ReferenceIssue(
                "COGNITION_MATERIAL", "NOT_DELIVERED", field, ref,
                guidance="Use a delivered evidence, observation span or grounded claim reference.",
            )
        return BoundRef(ref=key, version=pin.rsplit("@", 1)[-1])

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
            assigned_hypotheses=targets if capability == "diagnosis.verifier" else None,
            inline_claim_sources=inline_sources(proposal),
        )
    except ReferenceIssue as error:
        error.field = proposal_field(proposal, error.field, error.ref)
        raise
    if previous is None:
        changed = (
            any(prior.get(row.ref) != row for row in (*commit.hypotheses, *commit.claims))
            or edges != state.relations
            or any(reasons.get(ref) != reason for ref, reason in commit.explanations.items())
        )
        relations_added = len(set(state.relations) - set(edges))
        tx.record(case_id, kind="cognition_committed", changed=changed,
                  relations_added=relations_added, payload=commit.model_dump(mode="json"))
    else:
        event = next(e for e in events if e["kind"] == "cognition_committed"
                     and (e["payload"]["invocation"], e["payload"]["tool_call_id"]) == call)
        changed, relations_added = event["changed"], event.get("relations_added", 0)
    return {
        "status": "RECORDED" if changed else "UNCHANGED",
        **({"relations_added": relations_added} if commit.claims or commit.relations else {}),
        "hypotheses": [f"{h.ref}@{h.version}" for h in commit.hypotheses],
        "claims": [f"{claim.ref}@{claim.version}" for claim in commit.claims],
    }


def recover_cognition(tx, case_id):
    """Audit original references without applying today's epochs or read grants."""

    events = tx.diagnosis_events(case_id)
    state = EpistemicState.from_events(case_id, events)
    parties = tx.instances(case_id)
    for event in events:
        if event["kind"] != "cognition_committed":
            continue
        commit = event["payload"]
        actor = commit["producer"]["instance_handle"]
        if parties.get(actor, {}).get("capability") != commit["producer"]["role"]:
            raise ContractViolation("COGNITION_PRODUCER_MISMATCH")
        try:
            owner, reply, _ = tx.turn(case_id, commit["invocation"])
        except KeyError:
            raise ContractViolation("COGNITION_CALL_MISSING") from None
        if owner != actor or not reply or not any(
            call["id"] == commit["tool_call_id"] for call in reply["tool_calls"]
        ):
            raise ContractViolation("COGNITION_CALL_MISMATCH")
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
                window = tx.raw_outputs(case_id).read_range(
                    raw.digest, raw.captured_bytes, span.start_byte, span.end_byte, account=lambda _: None,
                )
                valid = sha256(window.data).hexdigest() == span.slice_digest
        if not valid:
            raise ContractViolation("COGNITION_SOURCE_CORRUPT")
    return state
