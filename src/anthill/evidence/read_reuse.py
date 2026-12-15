"""Reuse only the same authorized, fresh observation under known epochs."""

from datetime import datetime, timedelta

from anthill.evidence.capture import capture_matches_request
from anthill.evidence.observations import ObservationRecord

DYNAMIC_OBSERVATION_MAX_AGE = timedelta(minutes=10)


def observation_fresh(row: "ObservationRecord", now: datetime) -> bool:
    """Age policy only. Callers still check current epochs, permissions and the active source."""
    if row.payload.get("source") == "CTBENCH_STATIC_REPLAY":
        return True
    return now - DYNAMIC_OBSERVATION_MAX_AGE <= row.collected_at <= now


def reusable_observation(request, observations, epochs, evaluated_at: datetime):
    return next(
        (
            row
            for row in reversed(observations)
            if row.case_id == request.case_id
            and row.request
            and row.device == request.device
            and row.request.command == request.command
            and capture_matches_request(row)
            and row.usable_stdout
            and not row.truncated
            and not row.error_code
            and all(
                not ref.truncated and ref.capture_complete
                for ref in row.raw_output_refs
                if ref.stream == "stdout"
            )
            and row.matches_epochs(epochs)
            and observation_fresh(row, evaluated_at)
        ),
        None,
    )
