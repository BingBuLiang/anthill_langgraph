"""Independent-evaluation delivery and applicability in one SQLite snapshot."""

from anthill.contracts.errors import ContractViolation, DomainError
from anthill.evidence.references import evidence_pin
from anthill.host.decision_sources import (
    current_epochs,
    evidence_source,
    material_delivered,
    response_sources,
    source_is_current,
)
from anthill.reasoning.epistemic_state import EpistemicState
from anthill.reasoning.reports import (
    authentic_evaluation,
    evaluation_for,
    evaluations,
    formal_request,
)
from anthill.reasoning.reports import (
    record_evaluation as _record_evaluation,
)
from anthill.reasoning.versions import canonical_ref


def evaluation_delivered(tx, case_id, actor, ref):
    """Only a confirmed REPORT containing the exact visible pin can confer delivery."""
    row = evaluation_for(tx, case_id, ref)
    if row is None:
        return False
    delivered = {
        int(sequence)
        for event in tx.diagnosis_events(case_id)
        if event["kind"] == "delivery" and event["actor"] == actor
        for sequence, refs in event.get("references", {}).items()
        if ref in refs
    }
    for sequence, event in tx.confirmed(case_id, actor):
        if sequence not in delivered or "message_id" not in event:
            continue
        message = tx.message(case_id, event["message_id"])
        if (
            message["primitive"] == "REPORT"
            and message["receiver"] == actor
            and tx.message(case_id, row["request_id"])["sender"] == actor
            and message["request_id"] == row["request_id"]
            and message["sender"] == row["actor"]
            and ref in message["references"]
        ):
            return True
    return False


def validate_report(tx, case_id, actor, inbound, pins):
    """Ordinary REPORTs need no evaluation; formal validation must provide every assigned target."""
    context = formal_request(tx, case_id, inbound)
    if context is None:
        return
    request, targets = context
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


def current_evaluations(tx, case_id, actor, state):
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
        if any(not source_is_current(tx, case_id, pin) for pin in sources):
            continue
        active[row["ref"]] = {**verdict, "source_pins": sources}
    return active


def require_selected_evaluations(target, refs, *, current, delivered, finish_pins):
    if any(ref not in finish_pins or ref not in delivered for ref in refs):
        raise ContractViolation("RCA_EVALUATION_NOT_CITED_OR_DELIVERED")
    candidates = [current.get(ref) for ref in refs]
    if any(item is None for item in candidates):
        raise ContractViolation("RCA_EVALUATION_NOT_APPLICABLE")
    if any(item["target_ref"] != target for item in candidates):
        raise ContractViolation("RCA_EVALUATION_TARGET_MISMATCH")
    if any(
        item["target_ref"] == target and item["verdict"] == "REFUTED" for item in current.values()
    ):
        raise ContractViolation("RCA_CONTESTED_MECHANISM")
    if not candidates or any(
        item["coverage"] != "FULL_MECHANISM" or item["verdict"] != "SUPPORTED"
        for item in candidates
    ):
        raise ContractViolation("RCA_INDEPENDENT_HVA_EVALUATION_REQUIRED")


def record_evaluation(tx, case_id, actor, assessment, *, resolve):
    received = material_delivered(tx, case_id, actor)

    def bind_version(ref, field, version, kind):
        if ref != f"{canonical_ref(ref)}@{version}" or ref not in received:
            raise ContractViolation("EVALUATION_EVIDENCE_DENIED")

    def freeze_basis(pins):
        closure = {}
        if any(pin.startswith("claim:") for pin in pins):
            state = EpistemicState.from_events(case_id, tx.diagnosis_events(case_id))
            epochs = current_epochs(tx, case_id)
            bind, _ = response_sources(tx, case_id, actor, epochs, state, bind_version)
        for pin in pins:
            if not pin.startswith("claim:"):
                if not source_is_current(tx, case_id, pin):
                    raise ContractViolation("EVALUATION_EVIDENCE_DENIED")
                continue
            try:
                decision = bind(pin, "references")
                sources = []
                for source in decision.sources:
                    if source.span is not None:
                        sources.append(source.span.span_id)
                    else:
                        row, _, _ = evidence_source(tx, case_id, source.evidence_id, epochs=epochs)
                        sources.append(f"{row.evidence_id}@{evidence_pin(row)}")
            except DomainError:
                raise ContractViolation("EVALUATION_EVIDENCE_DENIED") from None
            closure[pin] = {
                "claims": [f"{claim.ref}@{claim.version}" for claim in decision.claims],
                "evidence": sources,
            }
        return closure

    return _record_evaluation(
        tx,
        case_id,
        actor,
        assessment,
        resolve=resolve,
        freeze_basis=freeze_basis,
        delivered_material=received,
    )
