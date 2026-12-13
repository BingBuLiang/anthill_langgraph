"""Immutable independent judgments over existing E–C–H versioned subjects."""

from secrets import token_urlsafe

from anthill.case.records import CaseStatus
from anthill.contracts.errors import ContractViolation
from anthill.reasoning.epistemic_state import EpistemicState
from anthill.reasoning.records import IndependentEvaluation
from anthill.reasoning.versions import canonical_ref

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
        and actor == request["receiver"]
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


def validate_report(tx, case_id, actor, inbound, pins):
    """Ordinary REPORTs need no evaluation; formal validation must provide every assigned target."""
    context = formal_request(tx, case_id, inbound)
    if context is None:
        if any(ref.startswith("v:") for ref in pins):
            raise ContractViolation("REPORT_EVALUATION_PROVENANCE")
        return
    request, targets = context
    if tx.relations(case_id).get(inbound) != (request["sender"], actor):
        raise ContractViolation("REPORT_EVALUATION_PROVENANCE")
    judged = set()
    for ref in pins:
        if not ref.startswith("v:"):
            continue
        row = evaluation_for(tx, case_id, ref)
        if not authentic_evaluation(tx, case_id, row, request, targets) or row["actor"] != actor:
            raise ContractViolation("REPORT_EVALUATION_PROVENANCE")
        judged.add(row["evaluation"]["target_ref"])
    if judged != set(targets):
        raise ContractViolation("REPORT_EVALUATION_REQUIRED")


def current_evaluations(tx, case_id, actor, state, source_is_current):
    """Classify applicability separately from delivery; a hidden counter can still block RCA."""
    active = {}
    for row in evaluations(tx, case_id):
        context = formal_request(tx, case_id, row["request_id"])
        if context is None or not authentic_evaluation(tx, case_id, row, *context):
            continue
        verdict = row["evaluation"]
        if row["actor"] == actor:
            continue
        closure = row.get("claim_basis", {})
        proofs = [closure.get(pin) for pin in verdict["references"] if pin.startswith("claim:")]
        if any(
            proof is None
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
        if any(not source_is_current(pin) for pin in sources):
            continue
        active[row["ref"]] = {**verdict, "source_pins": sources}
    return active


def current_target(state, target):
    key = canonical_ref(target)
    hypothesis = state.hypothesis(key)
    if hypothesis is not None:
        return target == f"{key}@{hypothesis.snapshot_version}"
    claim = state.claims.get(key)
    return claim is not None and target == f"{key}@{claim.version}"


def record_evaluation(
    tx, case_id, actor, request_id, evaluation, *, delivered_targets, resolve, freeze_basis, delivered_material,
):
    """Bind the supplied identity at production only. An accepted REPORT later closes the request."""
    role = tx.instances(case_id).get(actor)
    if (
        actor != VERIFIER or not role or role["capability"] != VERIFIER or role["status"] != "RUNNING"
        or tx.relations(case_id).get(request_id) != (GENERAL, actor)
        or tx.get(case_id).status != CaseStatus.RUNNING
        or (context := formal_request(tx, case_id, request_id)) is None
    ):
        raise ContractViolation("EVALUATION_REQUIRES_FORMAL_REQUEST")
    _, targets = context
    target = evaluation.target_ref
    state = EpistemicState.from_events(case_id, tx.diagnosis_events(case_id))
    if target not in targets or not current_target(state, target):
        raise ContractViolation("EVALUATION_TARGET_MISMATCH")
    if target not in delivered_targets:
        raise ContractViolation("EVALUATION_REQUEST_NOT_DELIVERED")
    if resolve(tx, case_id, actor, target) != target:
        raise ContractViolation("EVALUATION_TARGET_MISMATCH")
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
        request_id=request_id,
        claim_basis=claim_basis,
        evaluation=evaluation.model_copy(update={"references": pins}).model_dump(mode="json"),
    )
    return ref
