"""Authorized and metered search over verified archive pages."""

from datetime import UTC, datetime
from hashlib import sha256
from json import dumps
from uuid import uuid4

from pydantic import ValidationError

from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.evidence.tools import (
    OBSERVATION_SEARCH_ACTIONS,
    SearchObservations,
)
from anthill.host.epochs import current_epochs
from anthill.host.evidence_access import search_locator_current
from anthill.host.permissions import ReadPermissionPolicy
from anthill.host.resources import BudgetResource
from anthill.network.capture import capture_within_projection
from anthill.network.raw_outputs import MAX_CAPTURE_BYTES
from anthill.network.read_reuse import observation_fresh


def prepare_archive_search(
    tx,
    case_id,
    actor,
    proposal: SearchObservations,
    *,
    store,
    allow_text,
    epochs,
    reserve,
):
    """Prepare a verified literal locator page; it is not delivery of raw evidence."""
    if store is None or not allow_text:
        raise PermissionDenied("ARCHIVE_TEXT_DISABLED")

    def source(current, oid):
        case = current.get(case_id)
        row = current.observation(case_id, oid)
        if (
            row is None
            or row.case_id != case_id
            or not row.usable_stdout
            or row.request is None
            or not row.matches_request(row.request)
            or not capture_within_projection(row)
        ):
            raise PermissionDenied("ARCHIVE_SOURCE_UNAVAILABLE")
        # Search distinguishes a denied device from an unavailable capture.
        ReadPermissionPolicy.for_task(case.task).check(case.task, row.request)
        if (
            not row.matches_epochs(epochs)
            or not row.matches_epochs(current_epochs(current, case_id))
            or not observation_fresh(row, datetime.now(UTC))
        ):
            raise PermissionDenied("ARCHIVE_SOURCE_STALE")
        ref = next((ref for ref in row.raw_output_refs if ref.stream == "stdout"), None)
        if ref is None or not 0 < ref.captured_bytes <= MAX_CAPTURE_BYTES:
            raise PermissionDenied("ARCHIVE_SOURCE_UNAVAILABLE")
        return ref

    captures = tuple(source(tx, oid) for oid in proposal.observations)
    needle = proposal.query.encode()
    key = (
        case_id,
        actor,
        proposal.model_dump(mode="json", exclude={"cursor"}),
        tuple(ref.digest for ref in captures),
    )

    def cursor(index, position):
        signature = sha256(dumps((key, index, position), sort_keys=True).encode()).hexdigest()[:32]
        return f"{index}.{position}.{signature}"

    index = offset = 0
    if proposal.cursor:
        parts = proposal.cursor.split(".")
        if len(parts) != 3 or not parts[0].isdecimal() or not parts[1].isdecimal():
            raise PermissionDenied("ARCHIVE_CURSOR_INVALID")
        index, offset = map(int, parts[:2])
        if not (
            index < len(captures)
            and proposal.cursor == cursor(index, offset)
            and any(
                event.get("result", {}).get("next_cursor") == proposal.cursor
                for _, events in tx.history(case_id, actor)
                for event in events
                if event.get("name") in OBSERVATION_SEARCH_ACTIONS
                and isinstance(event.get("result"), dict)
            )
        ):
            raise PermissionDenied("ARCHIVE_CURSOR_INVALID")
    ref, oid = captures[index], proposal.observations[index]
    start, end = (0, ref.captured_bytes)
    start = offset or start
    if not 0 <= start < end <= ref.captured_bytes:
        raise ContractViolation("ARCHIVE_RANGE_INVALID")
    case = tx.get(case_id)
    lease = f"archive:{actor}:{uuid4().hex}"
    acknowledged = next(
        (
            e["payload"].get("acknowledged_feedback", ())
            for e in reversed(tx.diagnosis_events(case_id))
            if e["kind"] == "provider_response" and e["payload"].get("actor") == actor
        ),
        (),
    )
    cached = None
    history = tx.history(case_id, actor)
    for reply, actions in history[-1:]:
        for item in actions:
            result = item.get("result")
            ordinal = item["ordinal"]
            if (
                item["name"] not in OBSERVATION_SEARCH_ACTIONS
                or not isinstance(result, dict)
                or [item["turn"], ordinal] not in acknowledged
                or "archive_revision" not in result
            ):
                continue
            submitted = reply["tool_calls"][ordinal]["function"]["arguments"]
            try:
                previous = SearchObservations.model_validate_json(submitted)
            except ValidationError:
                continue
            if previous == proposal and search_locator_current(tx, case_id, result):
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
        if not search_locator_current(
            fresh,
            case_id,
            {
                "observation_id": oid,
                "stream": "stdout",
                "blob_digest": ref.digest,
                "archive_revision": stamp,
            },
        ):
            return {"status": "ARCHIVE_SOURCE_STALE"}
        next_cursor = (
            cursor(index, page.next_offset)
            if page.next_offset is not None
            else cursor(index + 1, 0)
            if index + 1 < len(captures)
            else None
        )
        return {
            "status": "OK",
            "observation_id": oid,
            "stream": "stdout",
            "blob_digest": ref.digest,
            "archive_revision": stamp,
            "matching": "literal",
            "scanned_range": [start, page.scanned_until],
            "truncated": ref.truncated,
            "next_cursor": next_cursor,
            "match_locations": [
                {
                    "match_range": [match, match + len(needle)],
                    "restore": {"observation_id": oid, "line": line, "before": 1, "after": 1},
                }
                for (match, _), line in zip(page.windows, page.match_lines, strict=True)
            ],
            "meaning": "Literal locations in the verified capture only, not a citation or absence.",
        }

    return perform, commit
