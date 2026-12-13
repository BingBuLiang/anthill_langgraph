"""Case result admission, separate from generic transport and terminal persistence."""

from functools import partial
from hashlib import sha256
from re import fullmatch

from anthill.reasoning.diagnosis import DiagnosisBasisBinding
from anthill.case.diagnosis import DiagnosisResult
from anthill.contracts.errors import ContractViolation
from anthill.ctbench.scoring import scoring_line
from anthill.evidence.decision_basis import bind_source, evidence_version
from anthill.evidence.epochs import current_epochs
from anthill.host.history import material_delivered
from anthill.host.decision_sources import (
    evidence_source,
    response_sources,
    source_is_current,
)
from anthill.host.report_authority import evaluation_delivered
from anthill.reasoning.reports import current_evaluations, current_target
from anthill.reasoning.decision import (
    TERMINAL_PROPOSAL, candidate_for, evaluate_response, require_selected_evaluations,
)
from anthill.reasoning.decision_basis import index_cited_claims
from anthill.reasoning.epistemic_state import EpistemicState


def admit_finish(tx, case_id, actor, content, pins, identity):
    """Check every citation, evidence anchor and dependency on the terminal write snapshot."""
    if tx.execution(case_id)[0] != actor:
        raise ContractViolation("FINISH_ROOT_REQUIRED")
    [proposal_ref, *extra] = [pin for pin in pins if pin.startswith("result:")] or [None]
    candidate = candidate_for(tx, case_id, proposal_ref)
    if extra or candidate is None or candidate["actor"] != actor:
        raise ContractViolation("FINISH_PROPOSAL_REQUIRED")
    action = TERMINAL_PROPOSAL.validate_python(candidate["proposal"])
    case = tx.get(case_id)
    epochs = current_epochs(tx, case_id)
    state = EpistemicState.from_events(case_id, tx.diagnosis_events(case_id))
    received = material_delivered(tx, case_id, actor)
    applicable = partial(source_is_current, tx, case_id)
    current = current_evaluations(tx, case_id, actor, state, applicable)
    delivered = {ref for ref in current if evaluation_delivered(tx, case_id, actor, ref)}
    finish_pins = set(pins)
    stamped_evidence = evidence_version(epochs, tx.evidence(case_id))

    def bind_version(ref, field, version, kind):
        key = ref.rsplit("@", 1)[0]
        if ref != f"{key}@{version}" or ref not in received:
            raise ContractViolation(f"{kind}_VERSION_NOT_CURRENT_OR_DELIVERED")
        return key

    def adopt_evaluation(ref, field):
        if ref not in delivered or ref not in finish_pins:
            raise ContractViolation("RCA_EVALUATION_NOT_CITED_OR_DELIVERED")
        evaluation = current[ref]
        if not current_target(state, evaluation["target_ref"]):
            raise ContractViolation("RCA_EVALUATION_TARGET_MISMATCH")
        if evaluation["source_pins"]:
            return DiagnosisBasisBinding(
                reference=ref,
                sources=tuple(
                    bind_source(*evidence_source(tx, case_id, source, epochs=epochs))
                    for source in evaluation["source_pins"]
                ),
            )
        return None

    def assemble(proposal, chosen, anchors, bindings, basis):
        adopted = {ref for ref in finish_pins if ref.startswith("v:")}
        if adopted != set(proposal.evaluation_refs):
            raise ContractViolation("FINISH_EVALUATION_CITATIONS_MISMATCH")
        versions = {
            source.evidence_id: source.version
            for source in (*bindings.values(), *(row for item in basis for row in item.sources))
        }
        return DiagnosisResult(
            case_id=case_id,
            case_revision=case.revision + 1,
            action_identity=identity,
            action_digest=sha256(repr((content, tuple(pins))).encode()).hexdigest(),
            proposal=proposal,
            localization={ref: anchor.localization for ref, anchor in anchors.items()},
            mechanisms={ref: row.mechanism for ref, row in chosen.items()},
            anchor_bindings=bindings,
            basis_bindings=index_cited_claims(basis),
            configuration_sources={
                ref: bound.config_path
                for ref, bound in bindings.items()
                if bound.config_path is not None and anchors[ref].kind == "CONFIGURATION"
            },
            fault_reasons={
                ref: anchor.fault_reason for ref, anchor in anchors.items() if anchor.fault_reason
            },
            evidence_versions=versions,
            evidence_ids=tuple(sorted(versions)),
            config_epoch=epochs.config_epoch,
        )

    result, error = evaluate_response(
        action,
        case=case,
        state=state,
        evidence_version=stamped_evidence,
        bind_version=bind_version,
        sources=partial(response_sources, tx, case_id, actor, epochs, state, bind_version),
        require_evaluations=partial(
            require_selected_evaluations, state=state, current=current, delivered=delivered,
            finish_pins=finish_pins, source_is_current=applicable,
        ),
        bind_evaluation=adopt_evaluation,
        check_output=scoring_line,
        assemble=assemble,
    )
    if error is not None:
        code = error.get("code", "")
        raise ContractViolation(
            code if fullmatch("[A-Z][A-Z0-9_]*", code) else "FINISH_ADMISSION_DENIED"
        )
    assert result is not None
    return result
