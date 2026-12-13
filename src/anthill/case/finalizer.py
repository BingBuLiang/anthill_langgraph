"""Read and present a committed result; never decide or write a terminal state."""

from anthill.contracts.commands import CaseRunResult
from anthill.entrypoints.presentation import render_diagnosis_result, render_diagnosis_stop
from anthill.infrastructure.diagnosis_trace import diagnosis_snapshot
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


def finalize_diagnosis(store: SQLiteDomainStore, case_id: str) -> CaseRunResult:
    with store.transaction(write=False) as tx:
        case = tx.get(case_id)
        snapshot = diagnosis_snapshot(tx, case_id)
    result = case.diagnosis_result
    terminal = snapshot["termination"]
    rendered = error = None
    if result:
        try:
            rendered = render_diagnosis_result(result, case.task.output_spec, case.task)
        except (ValueError, TypeError) as exc:
            error = str(exc)
    elif terminal:
        rendered = render_diagnosis_stop(case.status, terminal["reason_code"])
    return CaseRunResult(
        case_id=case_id, status=case.status,
        diagnosis_ref=f"diagnosis-{'result' if result else 'trace'}:{case_id}",
        diagnosis_result=result,
        diagnostic_decision=result.diagnostic_decision if result else None,
        presentation_error=error,
        termination=terminal,
        investigation_snapshot=snapshot["investigation_snapshot"],
        rendered_answer=rendered, diagnosis_trace=tuple(snapshot["events"]),
    )
