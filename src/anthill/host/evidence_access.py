"""Search authorized immutable captures and verify locator-only feedback."""

from hashlib import sha256
from json import dumps
from uuid import uuid4

from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.evidence.capture import capture_within_projection
from anthill.evidence.epochs import current_epochs
from pydantic import ValidationError

from anthill.evidence.proposals import (
    OBSERVATION_SEARCH_ACTIONS, SearchObservations, compile_search_observations,
)
from anthill.evidence.requests import SearchEvidenceAction
from anthill.host.permissions import ReadPermissionPolicy
from anthill.host.resources import BudgetResource
from anthill.network.raw_outputs import MAX_CAPTURE_BYTES, RawOutputError


def prepare_archive_search(tx, case_id, actor, selection, *, store, allow_text, epochs, reserve):
    """Prepare a verified literal locator page; it is not delivery of raw evidence."""
    if store is None or not allow_text:
        raise PermissionDenied("ARCHIVE_TEXT_DISABLED")

    def source(current, oid):
        case = current.get(case_id)
        row = current.observation(case_id, oid)
        if (row is None or row.status != "SUCCEEDED" or row.request is None or not row.matches_request(row.request)
                or not capture_within_projection(row)):
            raise PermissionDenied("ARCHIVE_SOURCE_UNAVAILABLE")
        ReadPermissionPolicy.for_task(case.task).check(case.task, row.request)
        if current.invalidations(case_id, f"ev:{oid}:raw-cli") or any(
            value is not None and row.payload.get(name) != value
            for name, value in epochs.model_dump().items()
        ):
            raise PermissionDenied("ARCHIVE_SOURCE_STALE")
        ref = next((ref for ref in row.raw_output_refs if ref.stream == "stdout"), None)
        if ref is None or not 0 < ref.captured_bytes <= MAX_CAPTURE_BYTES:
            raise PermissionDenied("ARCHIVE_SOURCE_UNAVAILABLE")
        return ref

    captures = tuple(source(tx, oid) for oid in selection.observation_ids)
    needle = selection.query.encode()
    key = (case_id, actor, selection.model_dump(mode="json", exclude={"cursor"}),
           tuple(ref.digest for ref in captures))

    def cursor(index, position):
        signature = sha256(dumps((key, index, position), sort_keys=True).encode()).hexdigest()[:32]
        return f"{index}.{position}.{signature}"

    index = offset = 0
    if selection.cursor:
        parts = selection.cursor.split(".")
        if len(parts) != 3 or not parts[0].isdecimal() or not parts[1].isdecimal():
            raise PermissionDenied("ARCHIVE_CURSOR_INVALID")
        index, offset = map(int, parts[:2])
        if not (index < len(captures) and selection.cursor == cursor(index, offset)
                and any(event.get("result", {}).get("next_cursor") == selection.cursor
                        for _, events in tx.history(case_id, actor)
                        for event in events if event.get("name") in OBSERVATION_SEARCH_ACTIONS
                        and isinstance(event.get("result"), dict))):
            raise PermissionDenied("ARCHIVE_CURSOR_INVALID")
    ref, oid = captures[index], selection.observation_ids[index]
    start, end = selection.byte_range or (0, ref.captured_bytes)
    start = offset or start
    if not 0 <= start < end <= ref.captured_bytes:
        raise ContractViolation("ARCHIVE_RANGE_INVALID")
    case = tx.get(case_id)
    lease = f"archive:{actor}:{uuid4().hex}"
    acknowledged = next((
        e["payload"].get("acknowledged_feedback", ())
        for e in reversed(tx.diagnosis_events(case_id))
        if e["kind"] == "provider_response" and e["payload"].get("actor") == actor
    ), ())
    cached = None
    history = tx.history(case_id, actor)
    for reply, actions in history[-1:]:
        for item in actions:
            result = item.get("result")
            ordinal = item["ordinal"]
            if (item["name"] not in OBSERVATION_SEARCH_ACTIONS or not isinstance(result, dict)
                    or [item["turn"], ordinal] not in acknowledged
                    or "archive_revision" not in result):
                continue
            submitted = reply["tool_calls"][ordinal]["function"]["arguments"]
            try:
                previous = (compile_search_observations(SearchObservations.model_validate_json(submitted))
                            if item["name"] == "search_observations"
                            else SearchEvidenceAction.model_validate_json(submitted))
            except ValidationError:
                continue
            if previous == selection and search_locator_current(tx, case_id, result):
                cached = result
                break
    quotas = {BudgetResource.EVIDENCE_ACCESS: 1}
    if cached is None:
        quotas[BudgetResource.ARCHIVE_SCAN_BYTES] = ref.captured_bytes
    reserve(tx, case_id, quotas, lease)
    scanned = 0

    def account(count):
        nonlocal scanned
        if scanned + count > ref.captured_bytes:
            raise PermissionDenied("ARCHIVE_SCAN_BUDGET")
        scanned += count

    async def perform():
        if cached is not None:
            return cached
        archive = store.raw_outputs(case_id)
        before = archive.archive_stamp(ref.digest, ref.captured_bytes)
        page = store.search_raw_output(case, oid, "stdout", needle, start, end, account=account)
        if archive.archive_stamp(ref.digest, ref.captured_bytes) != before:
            raise ContractViolation("EVIDENCE_FEEDBACK_ARCHIVE_CHANGED")
        return page, sha256(dumps(before).encode()).hexdigest()

    def commit(fresh, value, error):
        revision, ledger = fresh.budget(case_id)
        used = {BudgetResource.EVIDENCE_ACCESS: 1}
        if cached is None:
            used[BudgetResource.ARCHIVE_SCAN_BYTES] = scanned
        ledger.commit(lease, used)
        fresh.replace_budget(case_id, ledger, expected_revision=revision)
        try:
            current = source(fresh, oid) == ref
        except PermissionDenied:
            current = False
        if value is None or not current:
            return {"status": error or "ARCHIVE_SOURCE_STALE"}
        if cached is not None:
            if not search_locator_current(fresh, case_id, cached):
                return {"status": "ARCHIVE_SOURCE_STALE"}
            return {**cached, "status": "REUSED_QUERY"}
        page, stamp = value
        if not search_locator_current(fresh, case_id, {
            "observation_id": oid, "stream": "stdout", "blob_digest": ref.digest, "archive_revision": stamp,
        }):
            return {"status": "ARCHIVE_SOURCE_STALE"}
        next_cursor = (
            cursor(index, page.next_offset) if page.next_offset is not None
            else cursor(index + 1, 0) if index + 1 < len(captures) else None
        )
        return {
            "status": "OK", "observation_id": oid, "stream": "stdout",
            "blob_digest": ref.digest, "archive_revision": stamp,
            "matching": "literal", "scanned_range": [start, page.scanned_until],
            "truncated": ref.truncated, "next_cursor": next_cursor,
            "match_locations": [{
                "match_range": [match, match + len(needle)],
                "restore": {"observation_id": oid,
                            "line": line, "before": 1, "after": 1},
            } for (match, _), line in zip(page.windows, page.match_lines, strict=True)],
            "meaning": "Literal locations in the verified capture only, not a citation or absence.",
        }

    return perform, commit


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


def verified_restore(tx, case_id, result, material):
    """Bind cached text to its exact current archive slice before any projection."""
    pin = result.get("material_ref")
    if not pin or material(tx, case_id, pin) != pin:
        return None
    span = tx.span(case_id, pin)
    if not span or (
        span.observation_id != result.get("observation_id") or span.stream != result.get("stream")
        or span.start_byte != result.get("start_byte") or span.end_byte != result.get("end_byte")
        or span.blob_digest != result.get("_archive_digest")
        or not isinstance(result.get("text"), str)
        or sha256(result["text"].encode()).hexdigest() != span.slice_digest
    ):
        raise ContractViolation("ARCHIVE_SOURCE_CHANGED")
    return span
