"""Check observation grants, confirmed ranges and archived search locators."""

from datetime import UTC, datetime
from hashlib import sha256
from json import dumps

from anthill.contracts.errors import DomainError, PermissionDenied
from anthill.evidence.anchors import capture_for, verify_slice
from anthill.host.epochs import current_epochs
from anthill.host.history import delivery_receipt, material_delivered
from anthill.host.permissions import ReadPermissionPolicy
from anthill.network.capture import capture_within_projection
from anthill.network.raw_outputs import RawOutputError
from anthill.network.read_reuse import observation_fresh


def search_locator_current(tx, case_id, result):
    """Recheck that locator-only feedback still identifies the original capture."""
    if "observation_id" not in result:
        return result.get("status") == "ARCHIVE_SOURCE_STALE" and set(result) == {"status"}
    oid = result["observation_id"]
    row = tx.observation(case_id, oid)
    if not authorized_stdout(tx.get(case_id), row):
        return False
    if not row.matches_epochs(current_epochs(tx, case_id)) or not observation_fresh(
        row, datetime.now(UTC)
    ):
        return False
    try:
        ref = next((item for item in row.raw_output_refs if item.stream == result["stream"]), None)
        if ref is None or ref.digest != result["blob_digest"]:
            return False
        stamp = tx.raw_outputs(case_id).archive_stamp(ref.digest, ref.captured_bytes)
    except (PermissionDenied, RawOutputError):
        return False
    return sha256(dumps(stamp).encode()).hexdigest() == result["archive_revision"]


def authorize_observation(task, observation):
    if observation.request is None or not observation.matches_request(observation.request):
        return False
    try:
        ReadPermissionPolicy.for_task(task).check(task, observation.request)
    except DomainError:
        return False
    return True


def authorized_stdout(case, observation) -> bool:
    """Check both the requested scope and the physical capture, including historical reads."""
    return (
        observation is not None
        and observation.case_id == case.case_id
        and observation.usable_stdout
        and authorize_observation(case.task, observation)
        and capture_within_projection(observation)
    )


def delivered_archive_ranges(tx, case_id, actor, observation_id, stream, blob_digest):
    return [
        (span.start_byte, span.end_byte, span.slice_digest)
        for pin in material_delivered(tx, case_id, actor)
        if pin.startswith("E")
        for span in (tx.span(case_id, pin),)
        if (
            span
            and span.observation_id == observation_id
            and span.stream == stream
            and span.blob_digest == blob_digest
        )
    ]


def inspection_visible(tx, case_id, actor, result, allow_text):
    """Verify the exact historical range again before wire dispatch, without a new grant."""
    if not allow_text:
        return False
    pin = result.get("evidence_id")
    span = tx.span(case_id, pin)
    if not span or not delivery_receipt(tx, case_id, actor, pin):
        return False
    row = tx.observation(case_id, span.observation_id)
    if (
        not authorized_stdout(tx.get(case_id), row)
        or result.get("observation_id") != span.observation_id
        or result.get("byte_range") != [span.start_byte, span.end_byte]
    ):
        return False
    try:
        raw = capture_for(row, span)
        archive = tx.raw_outputs(case_id)
        data = archive.read_range(raw.digest, raw.captured_bytes, span.start_byte, span.end_byte).data
        verify_slice(span, data)
        return data == result["text"].encode()
    except (DomainError, RawOutputError):
        return False
