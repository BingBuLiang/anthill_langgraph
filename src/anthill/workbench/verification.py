"""Verification views built exclusively from the active recipient grant."""

from collections.abc import Callable, Iterator, Sequence

from anthill.workbench import working_set


def verification_handoffs(
    access, references: Sequence[str], span_refs: Sequence[str], *, projection_source: str,
) -> Iterator[tuple]:
    """Hints are never authority. Resolve every locator again for this grant."""
    locators = dict.fromkeys((observation_id, 0, None) for observation_id in references)
    for ref in span_refs:
        if (span := access.visible_span(ref)) is not None and span.stream == "stdout":
            locators[span.observation_id, span.start_byte, span.end_byte] = None
    for observation_id, start, end in locators:
        if access.archived_stdout_hint(observation_id, include_incomplete=True) is None:
            continue
        state = access.prepare_handoff(observation_id, end, start=start)
        if state is not None and state[0].get("windows"):
            yield ({**state[0], "_projection_source": projection_source}, *state[1:])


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
