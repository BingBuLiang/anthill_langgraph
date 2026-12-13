"""Bind independent evaluations to actual delivery and verified evidence in the Case transaction."""

from anthill.contracts.errors import ContractViolation, DomainError
from anthill.evidence.references import evidence_pin
from anthill.evidence.epochs import current_epochs
from anthill.host.history import delivered_messages, material_delivered
from anthill.host.decision_sources import (
    evidence_source,
    response_sources,
    source_is_current,
)
from anthill.reasoning.epistemic_state import EpistemicState
from anthill.reasoning.reports import evaluation_for, record_evaluation as _record_evaluation
from anthill.reasoning.versions import canonical_ref


def evaluation_delivered(tx, case_id, actor, ref):
    """Only a confirmed REPORT containing the exact visible pin can confer delivery."""
    row = evaluation_for(tx, case_id, ref)
    if row is None:
        return False
    for message_id, pins in delivered_messages(tx, case_id, actor):
        if ref not in pins:
            continue
        message = tx.message(case_id, message_id)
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


def record_evaluation(tx, case_id, actor, request_id, assessment, *, resolve):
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
        request_id,
        assessment,
        delivered_targets=dict(delivered_messages(tx, case_id, actor)).get(request_id, ()),
        resolve=resolve,
        freeze_basis=freeze_basis,
        delivered_material=received,
    )
