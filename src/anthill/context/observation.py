"""Authorized observation and span locators. Metadata is not a delivery receipt."""

from anthill.evidence.observations import ObservationRecord
from anthill.evidence.pool import EvidenceSpan

Source = tuple[ObservationRecord, EvidenceSpan]


def evidence_metadata(case_id: str, pin: str, source: Source) -> dict | None:
    observation, span = source
    if (observation.case_id != case_id or span.span_id != pin
            or span.observation_id != observation.observation_id):
        return None
    return {
        "version_ref": pin, "observation_id": span.observation_id,
        "stream": span.stream, "byte_range": [span.start_byte, span.end_byte],
        "operation": observation.operation, "device": observation.device,
        "truncated": observation.truncated,
    }


def observation_index(observations, *, actor: str, verification: bool) -> list[dict]:
    """Temporary discovery list. Verification defaults to the actor's own observations."""
    return [
        {
            "observation_id": row.observation_id, "device": row.device,
            "operation": row.operation, "status": row.status.value,
            "truncated": row.truncated,
            **({"cli_status": row.payload["cli_status"]} if row.payload.get("cli_status") else {}),
        }
        for row in observations if not verification or row.initiator == actor
    ]
