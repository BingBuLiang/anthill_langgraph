"""Assemble the formal Case result from an authorized, verified diagnosis."""

from collections.abc import Callable

from anthill.agents.general_diagnosis.supervisor import (
    ConcludeAction,
    DiagnosisTurn,
    PartialAction,
)
from anthill.communication.delivery import delivered_report_refs
from anthill.contracts.diagnosis import (
    DiagnosisDecisionProposal,
    DiagnosisResult,
)
from anthill.ctbench.scoring import scoring_line
from anthill.host.decision_sources import response_sources
from anthill.host.report_authority import require_selected_reports
from anthill.reasoning.decision import evaluate_response
from anthill.reasoning.decision_basis import index_cited_claims


def admit_response(
    projector, turn: DiagnosisTurn, *, action_identity: tuple[str, str],
    action_digest: str, validate_conclusion: Callable[[DiagnosisResult], None] | None = None,
) -> tuple[DiagnosisResult | None, dict | None]:
    """Bind the response to the confirmed snapshot; persistence rechecks it in its own transaction."""
    action = turn.action
    session = projector.session
    case = session.case
    snapshot = projector.model_snapshot
    assert snapshot is not None
    state = session.epistemic

    def assemble(proposal: DiagnosisDecisionProposal, chosen, anchors, bindings, basis_bindings):
        versions = {
            source.evidence_id: source.version
            for source in (*bindings.values(), *(source for ref in basis_bindings for source in ref.sources))
        }
        result = DiagnosisResult(
            case_id=case.case_id, case_revision=case.revision + 1,
            action_identity=action_identity, action_digest=action_digest,
            proposal=proposal,
            localization={ref: anchor.localization for ref, anchor in anchors.items()},
            mechanisms={ref: row.mechanism for ref, row in chosen.items()},
            anchor_bindings=bindings,
            configuration_sources={ref: item.config_path for ref, item in bindings.items()
                                   if item.config_path is not None and anchors[ref].kind == "CONFIGURATION"},
            fault_reasons={ref: anchor.fault_reason for ref, anchor in anchors.items() if anchor.fault_reason},
            basis_bindings=index_cited_claims(basis_bindings), evidence_ids=tuple(sorted(versions)),
            evidence_versions=versions, config_epoch=session.epochs.config_epoch,
        )
        if isinstance(action, ConcludeAction) and validate_conclusion is not None:
            validate_conclusion(result)
        return result

    return evaluate_response(
        turn, case=case, state=state, scope_revision=session.scope.revision,
        evidence_version=snapshot[2], material=projector.cognition_material,
        reports={row.report_ref: row for row in session.completed_reports.values() if row.report_ref},
        delivered=delivered_report_refs(session.trace.events) if isinstance(action, PartialAction) else set(),
        bind_version=session.bind_cognition_version, sources=lambda: response_sources(projector),
        require_reports=lambda selected, refs: require_selected_reports(
            session, selected, refs, projector.cognition_material, state=state,
        ),
        check_output=scoring_line, assemble=assemble,
    )
