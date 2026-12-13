"""Assemble the formal Case result from an authorized, verified diagnosis."""

from asyncio import CancelledError
from collections.abc import Callable
from hashlib import sha256

from pydantic import JsonValue

from anthill.agents.general_diagnosis.supervisor import (
    AbstainAction,
    ConcludeAction,
    DiagnosisTurn,
    PartialAction,
    TerminalAction,
)
from anthill.communication.delivery import delivered_report_refs
from anthill.contracts.diagnosis import (
    DiagnosisDecisionProposal,
    DiagnosisResult,
)
from anthill.contracts.enums import CaseStatus
from anthill.contracts.errors import ContractViolation
from anthill.ctbench.scoring import scoring_line
from anthill.host.cognition import reasoning_rejection, require_response_snapshot
from anthill.host.decision_sources import response_sources
from anthill.host.report_authority import require_selected_reports
from anthill.infrastructure.storage.sqlite_store import DomainTransaction
from anthill.network.raw_outputs import RawOutputError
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


def commit_response(
    projector, action: TerminalAction, revision: int, required_stop: str | None,
    tool_call: tuple[str, str], *, validate_conclusion: Callable[[DiagnosisResult], None] | None = None,
) -> JsonValue | None:
    session = projector.session
    digest = sha256(action.model_dump_json().encode()).hexdigest()
    if result := session.case.diagnosis_result:
        if result.action_identity == tool_call and result.action_digest == digest:
            return None
        return {"stage": "HOST_ADMISSION", "code": "CASE_ALREADY_FINALIZED",
                "reason": "The Case already has a formal response.", "retryable": False}

    session.refresh_projection_evidence()
    snapshot = projector.model_snapshot
    authority_kinds = {"cognition_committed", "verification_report", "verification_report_delivered"}
    authority = tuple(row for row in session.trace.events if row["kind"] in authority_kinds)
    try:
        require_response_snapshot(session, snapshot)
        if isinstance(action, ConcludeAction):
            journal_reports = {
                row["payload"].get("report_ref") for row in authority
                if row["kind"] == "verification_report" and row["payload"].get("report_ref")
            }
            if journal_reports != {
                row.report_ref for row in session.completed_reports.values() if row.report_ref
            }:
                raise ContractViolation("DECISION_REPORT_AUTHORITY_UNSYNCHRONIZED")
        turn = DiagnosisTurn(action=action)
        candidate, issue = admit_response(
            projector, turn, action_identity=tool_call, action_digest=digest,
            validate_conclusion=validate_conclusion,
        )
    except ContractViolation as exc:
        if isinstance(exc, RawOutputError) or str(exc) == "DECISION_ANCHOR_ARCHIVE_INTEGRITY":
            raise
        return reasoning_rejection(session, exc, revision, tool_call, extra={"committed": False})
    if issue is not None:
        session.trace.append("diagnosis_turn_rejected", {
            "diagnosis_revision": revision, "invocation": tool_call[0], "tool_call_id": tool_call[1],
            "reason": issue["reason"], "admission_issue": issue,
        })
        return issue
    assert candidate is not None
    status = CaseStatus.ABSTAINED if isinstance(action, AbstainAction) else CaseStatus.COMPLETED
    completed = session.case.advance(status, result=candidate)
    previous_budget_revision = session.budget_revision
    def validate_snapshot(tx: DomainTransaction) -> None:
        require_response_snapshot(session, snapshot, tx)
        if tuple(row for row in tx.diagnosis_events(session.case.case_id)
                 if row["kind"] in authority_kinds) != authority:
            raise ContractViolation("DECISION_REPORT_OR_COGNITION_AUTHORITY_CHANGED")
        if isinstance(action, ConcludeAction):
            # Re-evaluate independent support under the same snapshot as the commit.
            # Do not forward private authority errors through terminal correction.
            try:
                for hypothesis_ref, refs in candidate.proposal.reports_by_hypothesis.items():
                    require_selected_reports(
                        session, (hypothesis_ref,), refs, projector.cognition_material,
                        state=session.epistemic, tx=tx,
                    )
            except ContractViolation as exc:
                raise ContractViolation("DECISION_REPORT_OR_COGNITION_AUTHORITY_CHANGED") from exc
        session.persist_budget(tx)

    payload = {
        "action": action.model_dump(mode="json"),
        "diagnosis_revision": revision,
        "invocation": tool_call[0], "tool_call_id": tool_call[1], "action_digest": digest,
        "decision": turn.decision.value, "diagnostic_decision": candidate.diagnostic_decision,
        "proposal": candidate.proposal.model_dump(mode="json"),
        "host_admission": candidate.host_admission,
        "closing_trigger": required_stop,
    }
    try:
        session.trace.append("diagnosis_turn", payload, completion=completed, commit=validate_snapshot)
    except (Exception, CancelledError) as exc:
        if session.store is None:
            raise
        # Only the authoritative response, keyed to this action, can settle a lost acknowledgement.
        try:
            with session.store.transaction(write=False) as tx:
                saved = tx.get(session.case.case_id)
                revision_on_disk, _ = tx.budget(session.case.case_id, "VERIFICATION")
                events = tx.diagnosis_events(session.case.case_id)
        except Exception:
            raise ContractViolation("DIAGNOSIS_COMMIT_UNCONFIRMED") from exc
        session.budget_revision = revision_on_disk
        if saved.diagnosis_result != candidate:
            session.budget_revision = previous_budget_revision
            if isinstance(exc, ContractViolation) and str(exc) in {
                "DECISION_REPORT_OR_COGNITION_AUTHORITY_CHANGED",
                "DECISION_EVIDENCE_CHANGED", "REASONING_CONTEXT_CHANGED",
                "MODEL_CASE_CONTEXT_CHANGED", "DIAGNOSIS_READ_SCOPE_CHANGED",
                "TOPOLOGY_CONTEXT_CHANGED",
            }:
                if saved != session.case or events != tuple(session.trace.events):
                    session.decision_conflict = True
                session.trace.events[:] = events
                return reasoning_rejection(session, exc, revision, tool_call, extra={"committed": False})
            raise
        completed = saved
        session.trace.events[:] = events
    session.case = completed
    return None
