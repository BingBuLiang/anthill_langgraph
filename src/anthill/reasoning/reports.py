"""Immutable independent judgments over existing E–C–H versioned subjects."""

from secrets import token_urlsafe

from anthill.contracts.cognition import IndependentEvaluation
from anthill.contracts.errors import ContractViolation
from anthill.reasoning.epistemic_state import EpistemicState

VERIFIER = "diagnosis.verifier"
GENERAL = "diagnosis.general"


def evaluations(tx, case_id):
    return tuple(
        event for event in tx.diagnosis_events(case_id) if event["kind"] == "independent_evaluation"
    )


def evaluation_for(tx, case_id, ref):
    return next((event for event in evaluations(tx, case_id) if event["ref"] == ref), None)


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
    if identity.startswith("claim:") and any(
        row["kind"] == "cognition_committed"
        and any(
            item["ref"] == identity and item["version"] == number
            for item in row["payload"]["claims"]
        )
        for row in tx.diagnosis_events(case_id)
    ):
        return ref
    return None


def formal_request(tx, case_id, inbound):
    """Use original immutable parties and versioned targets, not free text."""
    if inbound is None:
        return None
    message = tx.message(case_id, inbound)
    parties = tx.instances(case_id)
    targets = tuple(ref for ref in message["references"] if resolve_target(tx, case_id, ref))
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
        and event.get("instance_handle") == message["receiver"]
        for event in tx.diagnosis_events(case_id)
    ):
        raise ContractViolation("EVALUATION_REQUEST_PROVENANCE")
    return message, targets


def authentic_evaluation(tx, case_id, row, request, targets):
    """Confirm immutable execution provenance independently of caller-supplied references."""
    if row is None or row["request_id"] != request["message_id"]:
        return False
    evidence = IndependentEvaluation.model_validate(row["evaluation"])
    actor = row["actor"]
    producer = tx.instances(case_id).get(actor)
    return (
        producer is not None
        and producer["capability"] == VERIFIER
        and actor != request["sender"]
        and evidence.target_ref in targets
        and any(
            event["kind"] == "action"
            and event["name"] == "evaluate_independently"
            and event["outcome"] == "EXECUTED"
            and event["actor"] == actor
            and event.get("result", {}).get("evaluation_ref") == row["ref"]
            for event in tx.diagnosis_events(case_id)
        )
    )


def record_evaluation(tx, case_id, actor, evaluation, *, resolve, freeze_basis, delivered_material):
    relation = next(
        (ref for ref, (_, callee) in tx.relations(case_id).items() if callee == actor), None
    )
    context = formal_request(tx, case_id, relation)
    if context is None or tx.instances(case_id)[actor]["capability"] != VERIFIER:
        raise ContractViolation("EVALUATION_REQUIRES_FORMAL_REQUEST")
    request, targets = context
    if (
        evaluation.target_ref not in targets
        or resolve(tx, case_id, actor, evaluation.target_ref) != evaluation.target_ref
    ):
        raise ContractViolation("EVALUATION_TARGET_MISMATCH")
    # SQLite binds all confirmations to actual active turns. A legitimate handoff
    # may follow confirmed receipt to the previous owner or move an unconfirmed REQUEST.
    confirmed = {
        sequence
        for event in tx.diagnosis_events(case_id)
        if event["kind"] == "delivery"
        for sequence, pins in event.get("references", {}).items()
        if evaluation.target_ref in pins
    }

    def received_by(recipient):
        return any(
            str(sequence) in confirmed and event.get("message_id") == relation
            for sequence, event in tx.confirmed(case_id, recipient)
        )

    if not received_by(actor) and not (
        evaluation.target_ref in delivered_material and received_by(request["receiver"])
    ):
        raise ContractViolation("EVALUATION_REQUEST_NOT_DELIVERED")
    pins = [resolve(tx, case_id, actor, ref) for ref in evaluation.references]
    if len(set(pins)) != len(pins) or any(pin not in delivered_material for pin in pins):
        raise ContractViolation("EVALUATION_EVIDENCE_DENIED")
    claim_basis = freeze_basis(pins)
    ref = f"v:{token_urlsafe(9)}"
    tx.record(
        case_id,
        kind="independent_evaluation",
        ref=ref,
        actor=actor,
        request_id=relation,
        claim_basis=claim_basis,
        evaluation=evaluation.model_copy(update={"references": pins}).model_dump(mode="json"),
    )
    return ref
