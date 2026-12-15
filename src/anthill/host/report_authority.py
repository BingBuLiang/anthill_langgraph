"""Bind formal replies to the original request and verify their current sources."""

from anthill.case.records import CaseStatus
from anthill.contracts.errors import ContractViolation, DomainError
from anthill.contracts.references import ReferenceIssue, canonical_ref
from anthill.host.decision_sources import (
    current_epochs,
    response_sources,
    source_is_current,
)
from anthill.host.history import delivered_messages, material_delivered
from anthill.reasoning.graph import EpistemicState

VERIFIER = "diagnosis.verifier"
GENERAL = "diagnosis.general"


def resolve_target(tx, case_id, ref):
    """Match an exact existing Hypothesis/Claim snapshot. Bare references never bind."""
    identity, mark, version = ref.rpartition("@")
    if mark != "@" or not version.isascii() or not version.isdecimal():
        return None
    number = int(version)
    if number < 1 or str(number) != version:
        return None
    state = EpistemicState.from_events(case_id, tx.diagnosis_events(case_id))
    if state.hypothesis_at(identity, number) is not None:
        return ref
    if state.claim_at(identity, number) is not None:
        return ref
    return None


def request_targets(tx, case_id, actor, receiver, targets):
    """Only previously delivered, current versions may be assigned for verification."""
    if not targets:
        return []
    if actor != GENERAL or receiver != VERIFIER:
        raise ContractViolation("REQUEST_TARGET_ROLE_DENIED")
    state = EpistemicState.from_events(case_id, tx.diagnosis_events(case_id))
    delivered = material_delivered(tx, case_id, actor)
    for ref in targets:
        key = canonical_ref(ref)
        subject = state.hypothesis(key) or state.claims.get(key)
        if not subject or ref != f"{key}@{subject.version}" or ref not in delivered:
            raise ContractViolation("REQUEST_TARGET_UNAVAILABLE")
    return list(dict.fromkeys(targets))


def formal_request(tx, case_id, inbound):
    """Use original immutable parties and versioned targets, not free text."""
    if inbound is None:
        return None
    message = tx.message(case_id, inbound)
    parties = tx.instances(case_id)
    targets = tuple(message.get("targets", ()))
    if (
        message["primitive"] != "REQUEST"
        or not targets
        or parties[message["sender"]]["capability"] != GENERAL
        or parties[message["receiver"]]["capability"] != VERIFIER
    ):
        return None
    if not any(
        event["kind"] == "action"
        and event["name"] == "request"
        and event["outcome"] == "ACCEPTED"
        and event["actor"] == message["sender"]
        and event.get("request_id") == inbound
        for event in tx.diagnosis_events(case_id)
    ):
        raise ContractViolation("REPORT_REQUEST_PROVENANCE")
    return message, targets


def assigned_targets(tx, case_id, actor):
    """Only the targets confirmed on each open request can authorize its associations."""
    if actor != VERIFIER:
        return set()
    open_requests = tx.relations(case_id)
    return {
        pin for rid, shown in delivered_messages(tx, case_id, actor)
        if rid in open_requests and open_requests[rid][1] == actor
        and (request := formal_request(tx, case_id, rid))
        for pin in request[1] if pin in shown
    }


def validate_report(tx, case_id, actor, request_id, args, *, resolve, topology_basis=dict):
    if request_id not in tx.relations(case_id):
        raise ContractViolation("REPORT_REQUIRES_FORMAL_REQUEST")
    context = formal_request(tx, case_id, request_id)
    if context is None:
        if "reviews" in args:
            raise ContractViolation("REPORT_REQUIRES_FORMAL_REQUEST")
        return args["content"]

    delivered_material = material_delivered(tx, case_id, actor)

    def bind_version(ref, field, version, kind):
        if ref != f"{canonical_ref(ref)}@{version}" or ref not in delivered_material:
            raise ContractViolation("REPORT_EVIDENCE_DENIED")

    from anthill.reasoning.provenance import structural_dependencies
    from anthill.reasoning.records import BoundRef
    from anthill.topology.versions import topology_version

    def freeze_basis(pins):
        closure = {}
        bind = None
        epochs = current_epochs(tx, case_id)
        if any(pin.startswith("claim:") for pin in pins):
            basis = topology_basis() if any(e.source.ref.startswith("topology:") for e in state.relations) else {}
            bind, _ = response_sources(
                tx, case_id, actor, epochs, state, bind_version,
                topology_version=lambda ref: topology_version(basis[ref]) if ref in basis else None,
            )
        for pin in pins:
            if not pin.startswith("claim:"):
                if not source_is_current(tx, case_id, pin):
                    raise ContractViolation("REPORT_EVIDENCE_DENIED")
                continue
            try:
                assert bind is not None
                decision = bind(pin, "references")
                sources = [source.span.span_id for source in decision.sources]
            except DomainError:
                raise ContractViolation("REPORT_EVIDENCE_DENIED") from None
            ref, version = pin.rsplit("@", 1)
            dependencies = structural_dependencies(state, BoundRef(ref=ref, version=int(version)))
            closure[pin] = {
                **({"structure": {p.ref: p.version for p in dependencies}} if dependencies else {}),
                "claims": [f"{claim.ref}@{claim.version}" for claim in decision.claims],
                "evidence": sources,
            }
        return closure

    role = tx.instances(case_id).get(actor)
    if (
        actor != VERIFIER or not role or role["capability"] != VERIFIER or role["status"] != "RUNNING"
        or tx.relations(case_id).get(request_id) != (GENERAL, actor)
        or tx.get(case_id).status != CaseStatus.RUNNING
    ):
        raise ContractViolation("REPORT_REQUIRES_FORMAL_REQUEST")
    _, targets = context
    reviews = args.get("reviews", ())
    visible = set(dict(delivered_messages(tx, case_id, actor)).get(request_id, ()))
    state = EpistemicState.from_events(case_id, tx.diagnosis_events(case_id))
    judged = {}
    for item in reviews:
        target = item["target_ref"]
        key = canonical_ref(target)
        subject = state.hypothesis(key) or state.claims.get(key)
        if target not in targets or subject is None or target != f"{key}@{subject.version}":
            raise ContractViolation("REPORT_TARGET_MISMATCH")
        if target not in visible:
            raise ContractViolation("REPORT_REQUEST_NOT_DELIVERED")
        if resolve(tx, case_id, actor, target) != target:
            raise ContractViolation("REPORT_TARGET_MISMATCH")
        if target in judged:
            raise ContractViolation("REPORT_DUPLICATE_TARGET")
        pins = [resolve(tx, case_id, actor, ref) for ref in item["references"]]
        if (not pins and item["verdict"] in {"SUPPORTED", "REFUTED"}
                or len(set(pins)) != len(pins) or any(pin not in delivered_material for pin in pins)):
            raise ContractViolation("REPORT_EVIDENCE_DENIED")
        judged[target] = {**item, "references": pins}

    if set(judged) != set(targets):
        required = [target for target in dict.fromkeys(targets) if target in visible]
        raise ReferenceIssue(
            "REPORT", "REVIEWS_REQUIRED", "reviews", "",
            guidance="Send one REPORT with reviews for all requested versions. Ask for clarification "
                     "if a target was withheld. Do not include top-level content or references.",
            details={
                "message": "Every requested target requires its own judgment.",
                "required_targets": required,
                "reviewed_targets": list(judged),
                "missing_targets": [target for target in required if target not in judged],
                **({"targets_withheld": True} if not set(targets) <= visible else {}),
            },
        )
    basis = freeze_basis(dict.fromkeys(pin for item in judged.values() for pin in item["references"]))
    return {"reviews": list(judged.values()), "claim_basis": basis}


def formal_reports(tx, case_id):
    """Only an accepted reply closing its original request is authoritative."""
    events = tx.diagnosis_events(case_id)
    accepted = {
        (e.get("message_id"), e.get("request_id"), e["actor"])
        for e in events if e["kind"] == "action" and e["name"] == "report" and e["outcome"] == "ACCEPTED"
    }
    for e in events:
        if e["kind"] != "closed" or e["outcome"] != "REPORTED":
            continue
        mid, rid, sender = e["message_id"], e["request_id"], e["actor"]
        if (mid, rid, sender) not in accepted or sender != VERIFIER:
            continue
        msg = tx.message(case_id, mid, include_basis=True)
        if "reviews" not in msg:
            continue
        context = formal_request(tx, case_id, rid)
        if not context:
            continue
        request, targets = context
        if (msg["primitive"] == "REPORT" and msg["request_id"] == rid
                and msg["sender"] == sender == request["receiver"]
                and msg["receiver"] == request["sender"] != sender
                and len(msg["reviews"]) == len(set(targets))
                and {r["target_ref"] for r in msg["reviews"]} == set(targets)):
            yield msg


def current_reports(
    tx, case_id, actor, state, *, topology_version=lambda ref: None, source_current=None,
):
    """Keep every applicable reply, including counterevidence pending delivery."""
    active = {}
    if source_current is None:
        def source_current(pin):
            return source_is_current(tx, case_id, pin)
    for msg in formal_reports(tx, case_id):
        if msg["receiver"] != actor:
            continue
        closure = msg["claim_basis"]
        for verdict in msg["reviews"]:
            proofs = [closure.get(pin) for pin in verdict["references"] if pin.startswith("claim:")]
            if any(
                proof is None
                or any(topology_version(ref) != version for ref, version in proof.get("structure", {}).items())
                or any(
                    (obj := state.claims.get(canonical_ref(pin))) is None
                    or f"{obj.ref}@{obj.version}" != pin
                    for pin in proof["claims"]
                )
                for proof in proofs
            ):
                continue
            sources = tuple(
                dict.fromkeys(
                    source
                    for pin in verdict["references"]
                    for source in (closure[pin]["evidence"] if pin.startswith("claim:") else (pin,))
                )
            )
            if any(not source_current(pin) for pin in sources):
                continue
            active[msg["message_id"], verdict["target_ref"]] = {
                **verdict, "source_pins": sources,
                "claim_pins": tuple(dict.fromkeys(pin for proof in proofs for pin in proof["claims"])),
            }
    return active


def full_support(review):
    return (review["source_pins"] and review["coverage"] == "FULL_MECHANISM"
            and review["verdict"] == "SUPPORTED")


def require_selected_reports(target, refs, field, *, current, delivered):
    candidates = []
    for i, ref in enumerate(refs):
        if (ref, target) not in current or target not in delivered.get(ref, ()):
            mismatch = (ref, target) not in current and any(
                (ref, other) in current for other in delivered.get(ref, ()) if other != target
            )
            raise ReferenceIssue(
                "RCA", "REPORT_TARGET_MISMATCH" if mismatch else "REPORT_NOT_CITED_OR_DELIVERED",
                f"{field}[{i}]", "", guidance="Use a delivered, applicable REPORT for this exact mechanism.",
            )
        candidates.append(current[ref, target])
    if any(
        item["target_ref"] == target and item["verdict"] == "REFUTED" for item in current.values()
    ):
        raise ContractViolation("RCA_CONTESTED_MECHANISM")
    if not candidates or not all(full_support(item) for item in candidates):
        raise ContractViolation("RCA_INDEPENDENT_HVA_REPORT_REQUIRED")


def report_guidance(target, current, delivered):
    """Explain a failed save using only applicable sources and disclosed HVA judgments."""
    key = canonical_ref(target)
    visible = [
        review for (mid, pin), review in current.items()
        if pin in delivered.get(mid, ()) and canonical_ref(pin) == key
    ]
    exact = [review for review in visible if review["target_ref"] == target]
    if not exact:
        if visible:
            return (
                "The delivered REPORT concerns a different version of this hypothesis. "
                "Request fresh HVA review of the current version; old reviews cannot transfer."
            )
        return (
            "No applicable independent HVA REPORT has been delivered for this hypothesis. "
            "Request verification of its exact version and wait for the REPORT. "
            "A HANDOFF is not a REPORT."
        )
    if all(review["coverage"] == "PARTIAL" and review["verdict"] != "REFUTED" for review in exact):
        return (
            "The delivered REPORT coverage for this version is only PARTIAL. "
            "Investigate gaps and request reassessment, or save a grounded PARTIAL diagnosis "
            "with unresolved issues. CONCLUDE requires FULL_MECHANISM support."
        )
    return "Select a delivered FULL_MECHANISM, SUPPORTED REPORT for this version or reassess."


def select_support(action, current, delivered, received, result_ref):
    if action.kind == "CONCLUDE" and not action.reports:
        # Only a new proposal may resolve an omitted selection. FINISH never reselects.
        matches = [
            mid for (mid, target), review in current.items()
            if target == action.hypothesis and target in delivered.get(mid, ())
            and full_support(review)
        ]
        if result_ref is not None or len(matches) != 1:
            raise ReferenceIssue(
                "RCA", "INDEPENDENT_HVA_REPORT_REQUIRED", "reports", "",
                guidance=(
                    report_guidance(action.hypothesis, current, delivered)
                    if result_ref is None and action.hypothesis in received
                    else "Select delivered full support for this exact mechanism."
                ),
            )
        action = action.model_copy(update={"reports": tuple(matches)})
    return action


def delivered_review(state, current, delivered, ref, target):
    """Resolve an adopted judgment for either a complete or a partial finding."""
    if target not in delivered.get(ref, ()) or (ref, target) not in current:
        raise ContractViolation("RCA_REPORT_NOT_CITED_OR_DELIVERED")
    key = canonical_ref(target)
    subject = state.hypothesis(key) or state.claims.get(key)
    if subject is None or target != f"{key}@{subject.version}":
        raise ContractViolation("RCA_REPORT_TARGET_MISMATCH")
    return current[ref, target]
