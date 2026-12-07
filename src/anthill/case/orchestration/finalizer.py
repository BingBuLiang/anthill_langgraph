"""Case-side authority and persistence for the diagnosis supervisor's tools."""

from collections.abc import Callable, Mapping, Sequence

from pydantic import JsonValue

from anthill.case.orchestration.context_projector import DiagnosisContextProjector
from anthill.case.orchestration.report_admission import delivered_report_refs, report_wire
from anthill.case.orchestration.session import DiagnosisSession
from anthill.case.presentation import render_diagnosis_result, render_diagnosis_stop
from anthill.case.sqlite_store import DomainTransaction
from anthill.contracts.commands import CaseRunResult
from anthill.contracts.enums import (
    CaseStatus,
)
from anthill.diagnosis.general_diagnosis.supervisor import (
    AbstainAction,
    ConcludeAction,
    DiagnosisStop,
)
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.evidence.observations import InMemoryObservationStore


def _build_certainty_disclaimer(
    *,
    stop_code: str,
    stop_reason: str,
    trace_events: Sequence[Mapping[str, object]],
    observations: Sequence[object],
    competing_hypotheses: bool,
    archive_failed: bool,
) -> str:
    """Build an accurate certainty disclaimer from actual stop reasons and unresolved state."""
    reason_codes: set[str] = {stop_code}

    for event in trace_events:
        if event.get("kind") != "verification_report":
            continue
        payload = event.get("payload")
        if not isinstance(payload, Mapping):
            continue
        report_stop = payload.get("stop_reason")
        if isinstance(report_stop, str):
            reason_codes.add(report_stop)
        for code in payload.get("reason_codes", ()):
            if isinstance(code, str):
                reason_codes.add(code)

    obs_failed = archive_failed or any(
        getattr(obs, "raw_archive_status", None) == "FAILED"
        or getattr(getattr(obs, "status", None), "value", getattr(obs, "status", None))
        in {"FAILED", "TIMED_OUT"}
        for obs in observations
    )
    obs_permission = any(
        getattr(obs, "error_code", None) in {"PERMISSION_DENIED", "READ_NOT_AUTHORIZED"}
        for obs in observations
    )

    all_codes = reason_codes
    limitations: list[str] = []
    if all_codes & {
        "UNSUPPORTED",
        "UNSUPPORTED_SEMANTICS",
        "PREDICATE_UNREGISTERED",
        "CAPABILITY_UNAVAILABLE",
    }:
        limitations.append("predicate or verification capability unsupported")
    if all_codes & {"CHECKER_UNAVAILABLE", "REQUIREMENT_RULE_UNAVAILABLE"}:
        limitations.append("deterministic Checker unavailable")
    if (
        obs_permission
        or bool(all_codes & {"PERMISSION_DENIED", "READ_NOT_AUTHORIZED", "ASSIGNMENT_REJECTED"})
        or "READ_NOT_AUTHORIZED" in stop_reason
        or "PERMISSION_DENIED" in stop_reason
    ):
        limitations.append("read or verification permission denied")
    if all_codes & {
        "INVESTIGATION_BUDGET_EXHAUSTED",
        "LLM_CALL_BUDGET_EXHAUSTED",
        "LLM_LAST_CALL",
        "BUDGET_EXCEEDED",
        "VERIFICATION_BUDGET_EXHAUSTED",
        "SUPERVISOR_TURN_LIMIT",
        "ROUND_LIMIT",
        "DEADLINE_REACHED",
        "DIAGNOSIS_READ_DEADLINE",
        "DIAGNOSIS_ADMISSION_RETRY_EXHAUSTED",
    }:
        limitations.append("resource budget or turn/deadline limit exhausted")
    if obs_failed or bool(
        all_codes
        & {
            "RAW_OUTPUT_ARCHIVE_FAILED",
            "SUPERVISOR_MODEL_FAILED",
            "PLANNER_MODEL_FAILED",
            "CHECKER_EXECUTION_FAILED",
        }
    ):
        limitations.append("read or verification execution failed")
    if (
        bool(all_codes & {"NO_PROGRESS", "EVIDENCE_REQUIRED", "MISSING_EVIDENCE"})
        or (stop_code == "ABSTAIN" and not limitations)
    ):
        limitations.append("insufficient field evidence or unresolved material conditions")
    if competing_hypotheses:
        limitations.append("multiple competing explanations remain unresolved")
    if not limitations:
        limitations.append(f"undetermined limitation ({stop_code})")

    return (
        "Diagnosis abstained due to: "
        + "; ".join(limitations)
        + "."
    )


def finalize_diagnosis(
    *,
    session: DiagnosisSession,
    projector: DiagnosisContextProjector,
    stop: DiagnosisStop,
    no_progress: int,
    consecutive_rejections: JsonValue,
    persist_material: Callable[
        [DomainTransaction, str, InMemoryObservationStore, InMemoryEvidenceLedger], None
    ],
    failure_already_persisted: bool = False,
) -> CaseRunResult:
    status = (
        CaseStatus.COMPLETED
        if session.formal_result is not None
        else CaseStatus.FAILED
        if stop.failure_stage is not None
        else CaseStatus.ABSTAINED
    )

    def persist_stop(tx: DomainTransaction) -> None:
        persist_material(tx, session.case.case_id, InMemoryObservationStore(), session.ledger)
        session.persist_budget(tx)
        tx.replace(session.case.advance(status), expected_revision=session.case.revision)

    final_pack = projector.pack()
    cognition = projector.cognition_graph(bounded=False) or {"nodes": [], "relations": []}
    final_pack = final_pack.model_copy(update={"cognition_graph": cognition})
    action = session.approved_turn.action if session.approved_turn else None
    terminal_refs = {
        row.finding.finding_id for row in final_pack.finding_summary
        if row.finding.assertion_truth.value in {"TRUE", "FALSE"}
    }
    terminal_action = (
        session.approved_turn.action.kind
        if session.approved_turn
        and isinstance(session.approved_turn.action, (AbstainAction, ConcludeAction))
        else None
    )
    system_stop_code = stop.code if stop.code not in {"ABSTAIN", "CONCLUDE"} else None
    partial: dict[str, JsonValue] = {
        "stop_code": stop.code,
        "system_stop_code": system_stop_code,
        "terminal_action": terminal_action,
        "interaction_error": stop.interaction_error,
        "decision_stop_code": (
            stop.code
            if session.approved_turn
            and isinstance(session.approved_turn.action, (ConcludeAction, AbstainAction))
            else None
        ),
        "summary": stop.reason,
        "candidate_hypotheses": [
            row.ref for row in final_pack.epistemic_state.hypotheses
            if row.evidence_assessment != "REFUTED"
        ],
        "unresolved": list(action.unresolved) if isinstance(action, AbstainAction) else [],
        "follow_up": action.follow_up if isinstance(action, AbstainAction) else None,
        "supporting_spans": [
            span.model_dump(mode="json")
            for span in (session.access.spans(limit=None) if session.access else ())
        ],
        "verified_claims": sorted(terminal_refs),
        "verified_claim_details": [
            {"claim": claim.model_dump(mode="json"), **finding.model_dump(mode="json"),
             "applicability": "CURRENT"}
            for claim, finding in session.current_pairs() if finding.finding_id in terminal_refs
        ],
        "certainty_disclaimer": _build_certainty_disclaimer(
            stop_code=stop.code, stop_reason=stop.reason,
            trace_events=session.trace.events, observations=final_pack.observation_summary,
            competing_hypotheses=len(final_pack.epistemic_state.hypotheses) > 1,
            archive_failed=session.archive_failed,
        ),
    }
    delivered = delivered_report_refs(session.trace.events)
    reports = [
        report_wire(report) for report in session.completed_reports.values()
        if report.report_ref in delivered
    ]
    session.trace.append(
        "diagnosis_stopped",
        {
            "reason": stop.reason,
            "status": status.value,
            "stop_code": stop.code,
            "terminal_action": terminal_action,
            "system_stop_code": system_stop_code,
            **({"failure_stage": stop.failure_stage} if stop.failure_stage else {}),
            **({"interaction_error": stop.interaction_error} if stop.interaction_error else {}),
            "partial_diagnosis": partial if status is not CaseStatus.COMPLETED else None,
            "consecutive_no_progress": no_progress,
            "consecutive_rejections": consecutive_rejections,
            "verification_budget_used": {
                key.value: value for key, value in session.budget.used.items()
            },
            "verification_budget_limits": {
                key.value: value for key, value in session.budget.limits.items()
            },
            "epistemic_state": final_pack.epistemic_state.model_dump(mode="json"),
            "verification_reports": reports,
            "cognition_graph": cognition,
        },
        commit=(
            None if failure_already_persisted else
            persist_stop if session.formal_result is None else session.persist_budget
        ),
    )
    return CaseRunResult(
        case_id=session.case.case_id,
        status=status,
        diagnosis_ref=(
            f"diagnosis-result:{session.case.case_id}"
            if session.formal_result
            else f"diagnosis-trace:{session.case.case_id}"
        ),
        diagnosis_result=session.formal_result,
        partial_diagnosis=partial if status is not CaseStatus.COMPLETED else None,
        rendered_answer=(
            render_diagnosis_result(
                session.formal_result, session.case.task.output_spec, session.case.task
            )
            if session.formal_result
            else render_diagnosis_stop(status, stop.reason, partial)
        ),
        context_pack=final_pack,
        diagnosis_trace=tuple(session.trace.events),
    )
