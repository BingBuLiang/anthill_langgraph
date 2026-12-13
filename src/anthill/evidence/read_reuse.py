"""Eligibility for reusing a committed observation, without scheduling or charging a read."""

from collections.abc import Sequence
from datetime import datetime

from anthill.evidence.epochs import ContextEpochs
from anthill.evidence.feedback import ReadFeedback
from anthill.evidence.status import EvidenceReadStatus, ObservationStatus
from anthill.network.reads import READ_CLI, ReadRequest
from anthill.evidence.observation_records import ObservationRecord, observation_fresh
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.network.selectors import read_option_key


def diagnosis_read_key(
    request: ReadRequest, epochs: ContextEpochs,
) -> tuple[str, str | None, str | None]:
    return read_option_key(request), epochs.config_epoch, epochs.state_epoch


def reusable_read_feedback(
    cached: ReadFeedback | None, *, refresh_reason: str | None,
) -> ReadFeedback | None:
    """Return a prior capture that can satisfy the same read without a new sample."""
    if refresh_reason or cached is None:
        return None
    if cached.status is not ObservationStatus.SUCCEEDED or cached.truncated:
        return None
    if cached.evidence_status is EvidenceReadStatus.UNSUPPORTED:
        return None
    if cached.error_code == "DEVICE_OUTPUT_UNRECOGNISED":
        return None
    return cached


def _observation_is_reusable(row: ObservationRecord, epochs: ContextEpochs, evaluated_at: datetime) -> bool:
    return (
        row.status is ObservationStatus.SUCCEEDED
        and not row.truncated
        and (
            row.operation == READ_CLI
            or row.normalization_status not in {"FAILED", "UNSUPPORTED"}
        )
        and row.raw_archive_status != "FAILED"
        and all(
            expected is None or row.payload.get(name) == expected
            for name, expected in epochs.model_dump().items()
        )
        and observation_fresh(row, evaluated_at)
    )


def reusable_observation(
    key: tuple[str, str | None, str | None], previous: ReadFeedback | None, *, case_id: str,
    epochs: ContextEpochs,
    observations: Sequence[ObservationRecord], ledger: InMemoryEvidenceLedger, evaluated_at: datetime,
) -> tuple[ReadFeedback, ObservationRecord] | None:
    if previous is not None and reusable_read_feedback(previous, refresh_reason=None) is None:
        return None
    source = next(
        (
            row
            for row in reversed(observations)
            if row.request is not None
            and (previous is None or previous.observation_id == row.observation_id)
            and diagnosis_read_key(row.request, epochs) == key
            and _observation_is_reusable(row, epochs, evaluated_at)
        ),
        None,
    )
    if source is None or source.request is None:
        return None
    refs = tuple(
        row.evidence_id
        for row in ledger.active_for_case(case_id)
        if row.observation_id == source.observation_id
    )
    if previous is not None and not set(previous.evidence_refs) <= set(refs):
        return None
    if not refs:
        return None
    if previous is not None:
        return previous, source
    return ReadFeedback(
        request=source.request,
        observation_id=source.observation_id,
        status=source.status,
        evidence_status=EvidenceReadStatus.ACQUIRED,
        evidence_refs=refs,
        truncated=False,
        adapter_calls=0,
        physical_reads=0,
        capture_scope=source.payload.get("capture_scope"),
    ), source
