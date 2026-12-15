"""Check observation grants, confirmed ranges and archived search locators."""

from hashlib import sha256
from json import dumps

from anthill.contracts.errors import DomainError, PermissionDenied
from anthill.evidence.capture import capture_within_projection
from anthill.evidence.epochs import current_epochs
from anthill.host.history import material_delivered
from anthill.host.permissions import ReadPermissionPolicy
from anthill.network.raw_outputs import RawOutputError


def search_locator_current(tx, case_id, result):
    """Recheck that locator-only feedback still identifies the original capture."""
    if "observation_id" not in result:
        return result.get("status") == "ARCHIVE_SOURCE_STALE" and set(result) == {"status"}
    oid = result["observation_id"]
    row = tx.observation(case_id, oid)
    if (row is None or row.status != "SUCCEEDED" or row.request is None or not row.matches_request(row.request)
            or not capture_within_projection(row)):
        return False
    if tx.invalidations(case_id, f"ev:{oid}:raw-cli") or any(
        value is not None and row.payload.get(key) != value
        for key, value in current_epochs(tx, case_id).model_dump().items()
    ):
        return False
    try:
        case = tx.get(case_id)
        ReadPermissionPolicy.for_task(case.task).check(case.task, row.request)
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


def delivered_archive_ranges(tx, case_id, actor, observation_id, stream, blob_digest):
    return [
        (span.start_byte, span.end_byte, span.slice_digest)
        for pin in material_delivered(tx, case_id, actor) if pin.startswith("span:")
        for span in (tx.span(case_id, pin),)
        if (span and span.observation_id == observation_id and span.stream == stream
            and span.blob_digest == blob_digest)
    ]
