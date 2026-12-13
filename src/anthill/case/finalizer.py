"""Record how diagnosis execution stopped and present the committed response."""

from collections.abc import Callable

from pydantic import JsonValue

from anthill.case.orchestration.context_projector import DiagnosisContextProjector
from anthill.host.report_authority import assess_reports
from anthill.communication.delivery import report_audit
from anthill.reasoning.reports import report_is_current
from anthill.communication.delivery import delivered_report_refs
from anthill.host.diagnosis_session import DiagnosisSession
from anthill.entrypoints.presentation import render_diagnosis_result, render_diagnosis_stop
from anthill.infrastructure.storage.sqlite_store import DomainTransaction
from anthill.contracts.commands import CaseRunResult
from anthill.contracts.enums import CaseStatus
from anthill.agents.general_diagnosis.supervisor import DiagnosisStop
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.evidence.observations import InMemoryObservationStore


def finalize_diagnosis(
    *,
    session: DiagnosisSession,
    projector: DiagnosisContextProjector,
    stop: DiagnosisStop,
    consecutive_rejections: JsonValue,
    persist_material: Callable[
        [DomainTransaction, str, InMemoryObservationStore, InMemoryEvidenceLedger], None
    ],
    failure_already_persisted: bool = False,
) -> CaseRunResult:
    result = session.case.diagnosis_result
    status = (
        session.case.status if result else CaseStatus.FAILED if stop.failure_stage else CaseStatus.STOPPED
    )

    def persist_stop(tx: DomainTransaction) -> None:
        persist_material(tx, session.case.case_id, InMemoryObservationStore(), session.ledger)
        session.persist_budget(tx)
        tx.replace(session.case.advance(status), expected_revision=session.case.revision)

    final_pack = projector.pack()
    cognition = projector.cognition_graph(bounded=False) or {"nodes": [], "relations": []}
    delivered = delivered_report_refs(session.trace.events)
    saved_reports = tuple(report for report in session.completed_reports.values() if report.report_ref)
    current = {
        report.report_ref for report in saved_reports if report_is_current(
            report, session.epistemic, session.scope.revision, session.case.task.revision,
            projector.cognition_material,
        )
    }
    eligible = set().union(*(
        assess_reports(session, ref, projector.cognition_material)[0]
        for ref in {report.target_ref for report in saved_reports if report.coverage == "FULL_MECHANISM"}
    ))
    reports = report_audit(
        saved_reports, session.trace.events, result,
        delivered=delivered, current=current, eligible=eligible,
    )
    final_pack = final_pack.model_copy(update={
        "cognition_graph": cognition,
        "prior_verification_reports": [row for row in reports if row["delivered"]],
    })
    formal = next((row["payload"] for row in reversed(session.trace.events)
                   if row["kind"] == "diagnosis_turn" and row["payload"].get("diagnostic_decision")), {})
    presentation_error = None
    if result:
        try:
            rendered = render_diagnosis_result(result, session.case.task.output_spec, session.case.task)
        except Exception as exc:
            rendered = None
            presentation_error = f"{type(exc).__name__}: {exc}"
    else:
        rendered = render_diagnosis_stop(status, stop.reason)

    termination: dict[str, JsonValue] = {
        "trigger": stop.trigger or formal.get("closing_trigger") or stop.code,
        "stop_code": stop.code,
        "reason": stop.reason,
        "secondary_causes": list(stop.secondary_causes),
        "role": "diagnosis.general",
        "stage": stop.failure_stage or "SETTLEMENT",
        "terminal_response": "accepted" if result else stop.terminal_response,
        "terminal_action": formal.get("decision") or stop.terminal_action,
        "interaction_error": stop.interaction_error,
        "verification_budget_used": {key.value: value for key, value in session.budget.used.items()},
        "verification_budget_limits": {key.value: value for key, value in session.budget.limits.items()},
    }
    snapshot: dict[str, JsonValue] | None = None
    if not result:
        snapshot = {
            "observation_refs": [row.observation_id for row in session.committed_observations],
            "evidence_refs": sorted(session.active_evidence_ids()),
            "hypothesis_refs": list(session.epistemic.hypothesis_refs),
            "claim_refs": sorted(session.epistemic.claims),
            "delivered_report_refs": sorted(delivered),
        }
    try:
        session.trace.append(
            "diagnosis_stopped",
            {
                **termination,
                "status": status.value,
                "diagnostic_decision": result.diagnostic_decision if result else None,
                "system_stop_code": stop.code if not result or formal.get("closing_trigger") else None,
                **({"failure_stage": stop.failure_stage} if stop.failure_stage else {}),
                **({"presentation_error": presentation_error} if presentation_error else {}),
                "investigation_snapshot": snapshot,
                "consecutive_rejections": consecutive_rejections,
                "epistemic_state": final_pack.epistemic_state.model_dump(mode="json"),
                "verification_reports": reports,
                "cognition_graph": cognition,
            },
            commit=(
                None if failure_already_persisted else
                session.persist_budget if result else persist_stop
            ),
        )
    except Exception as exc:
        if result is None:
            raise
        termination["audit_error"] = f"{type(exc).__name__}: {exc}"
    audit_events = tuple(session.trace.events)
    if session.store is not None:
        from anthill.communication.delivery import project_report_audit_events

        with session.store.transaction(write=False) as tx:
            audit_events = project_report_audit_events(tx, session.case.case_id, audit_events)
    return CaseRunResult(
        case_id=session.case.case_id,
        status=status,
        diagnosis_ref=f"diagnosis-{'result' if result else 'trace'}:{session.case.case_id}",
        diagnosis_result=result,
        diagnostic_decision=result.diagnostic_decision if result else None,
        presentation_error=presentation_error,
        termination=termination,
        investigation_snapshot=snapshot,
        rendered_answer=rendered,
        context_pack=final_pack,
        diagnosis_trace=audit_events,
    )
