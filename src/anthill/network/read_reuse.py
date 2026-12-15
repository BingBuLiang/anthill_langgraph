"""Reuse only the same authorized, fresh observation under known epochs."""

from datetime import datetime, timedelta

from anthill.evidence.observations import ObservationRecord
from anthill.network.selectors import read_option_key

DYNAMIC_OBSERVATION_MAX_AGE = timedelta(minutes=10)


def observation_fresh(row: "ObservationRecord", now: datetime) -> bool:
    """Age policy only. Callers still check current epochs, permissions and the active source."""
    if row.payload.get("source") == "CTBENCH_STATIC_REPLAY":
        return True
    return now - DYNAMIC_OBSERVATION_MAX_AGE <= row.collected_at <= now


def reusable_observation(request, observations, epochs, evaluated_at: datetime):
    key = read_option_key(request)
    return next(
        (
            row
            for row in reversed(observations)
            if row.case_id == request.case_id
            and row.request
            and row.matches_request(row.request)
            and read_option_key(row.request) == key
            and row.status == "SUCCEEDED"
            and not row.truncated
            and not row.error_code
            and row.exit_code in (None, 0)
            and row.raw_archive_status != "FAILED"
            and not row.payload.get("query_warning")
            and row.payload.get("cli_status") not in {"COMMAND_ERROR", "EMPTY_OUTPUT"}
            and row.matches_epochs(epochs)
            and observation_fresh(row, evaluated_at)
        ),
        None,
    )
