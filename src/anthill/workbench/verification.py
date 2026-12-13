"""Retain the existing authorized verification working-window selection."""

from collections.abc import Callable, Sequence

from anthill.workbench import working_set


def project_verification_windows(
    access, payload: dict, feedbacks: list[dict], fits: Callable[[dict], bool], *,
    explicit: Sequence[str],
) -> list[dict]:
    def fits_windows(windows: list[dict]) -> bool:
        if windows:
            payload["evidence_working_set"] = windows
        else:
            payload.pop("evidence_working_set", None)
        return fits(payload)

    context = payload.get("context", {})
    decisions, associated = working_set.projection_basis(
        context,
        explicit=explicit,
        confirmed_counter_reports=context.get("prior_verification_reports", ()),
    )
    windows = working_set.select_working_set(
        access, feedbacks, fits=fits_windows, terminal=payload.get("execution_phase") == "CLOSING",
        decision_refs=decisions, associated_refs=associated,
    )
    if windows:
        payload["evidence_working_set"] = windows
    else:
        payload.pop("evidence_working_set", None)
    return windows
