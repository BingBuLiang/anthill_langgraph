"""Bind search locator pages to current captures and the original actor."""

from datetime import UTC, datetime
from hashlib import sha256
from json import dumps
from uuid import uuid4

import re2
from pydantic import ValidationError

from anthill.case.records import current_epochs
from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.evidence.anchors import window_ref
from anthill.evidence.capture import capture_matches_request
from anthill.evidence.coverage import range_gaps
from anthill.evidence.observations import OBSERVATION_SEARCH_ACTIONS
from anthill.evidence.raw_outputs import MAX_CAPTURE_BYTES, RawOutputError
from anthill.evidence.read_reuse import observation_fresh
from anthill.evidence.windows import metered_ranges
from anthill.host.budget import BudgetResource, reserve_tool, settle_tool
from anthill.host.policy import authorize_observation, authorized_stdout
from anthill.host.tools import tool_failure

SEARCH_PAGE_SIZE = 10


class SearchSourcesDenied(PermissionDenied):
    def __init__(self, detail, usable):
        super().__init__(detail[0]["code"])
        self.detail = detail
        self.guidance = (
            f"Search did not run. Retry the same query with observations {', '.join(usable)}."
            if usable else "Search did not run. Select a current observation with usable stdout."
        )


def search_locator_current(tx, case_id, result):
    """Recheck the authorized captures behind the matching lines."""
    if "observation_id" not in result:
        return result.get("status") == "ARCHIVE_SOURCE_STALE" and set(result) == {"status"}
    if not all(search_locator_current(tx, case_id, item)
               for item in result.get("_other_sources", ())):
        return False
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


def _matching_lines(data, pattern, regex):
    """Yield the first match touching each LF-delimited line, including multiline hits."""
    start = through = 0
    while match := pattern.search(data, start):
        left, right = match.span()
        if right > left and right > through:
            begin = max(through, data.rfind(b"\n", through, left) + 1)
            while begin < right:
                through = data.find(b"\n", begin) + 1 or len(data)
                yield left, right, begin, through
                begin = through
        start = right if regex and right > left else left + 1
        if not regex and b"\n" not in pattern.pattern:
            start = max(start, through)
        if start >= len(data):
            break


def _attach_lines(tx, case_id, actor, result, lines, refs):
    """Meter whole lines at commit. A locator alone never grants a raw receipt."""
    available = tx.budget(case_id)[1].available(BudgetResource.MODEL_RAW_BYTES)
    prior, windows, cost = {}, [], 0
    pairs = zip(result["match_locations"], lines, strict=True)
    for index, (location, (start, data)) in enumerate(pairs):
        oid = location["restore"]["observation_id"]
        ref = refs[oid]
        if oid not in prior:
            prior[oid] = metered_ranges(tx, case_id, actor, oid, ref)
        end = start + len(data)
        required = sum(b - a for a, b in range_gaps((start, end), prior[oid]))
        if cost + required > available:
            location["raw_delivery"] = "ARCHIVE_DELIVERY_BUDGET"
            continue
        try:
            text = data.decode()
        except UnicodeDecodeError:
            location["raw_delivery"] = "ARCHIVE_INVALID_UTF8_RANGE"
            continue
        cost += required
        windows.append({
            "index": index, "observation_id": oid, "stream": "stdout",
            "start_byte": start, "end_byte": end, "text": text,
            "material_ref": window_ref(oid, start, end), "_archive_digest": ref.digest,
        })
    if cost:
        reserve_tool(tx, case_id, {BudgetResource.MODEL_RAW_BYTES: cost}, uuid4().hex, settle=True)
    result["_search_windows"] = windows
    return result


def prepare_search(
    tx,
    case_id,
    actor,
    proposal,
    *,
    store,
    feedback,
    epochs,
):
    """Locate matching lines and prepare authorized text for delivery."""
    def sources_for(current):
        case = current.get(case_id)
        captures, issues, usable = [], [], []
        for i, oid in enumerate(proposal.observations):
            row = current.observation(case_id, oid)
            code = "ARCHIVE_SOURCE_UNAVAILABLE"
            if (row is None or row.case_id != case_id or row.request is None
                    or not row.matches_request(row.request)):
                message = "No usable output is available. Remove this observation."
            elif not authorize_observation(case.task, row):
                code = "POLICY_DENIED"
                message = "Remove this observation. Its output is outside the current read scope."
            elif not row.usable_stdout or not capture_matches_request(row):
                if "COMMAND_ERROR" in (row.error_code, row.payload.get("cli_status")):
                    message = "The CLI command failed. Remove this observation from the search."
                else:
                    message = "No usable stdout was captured. Select a successful observation."
            elif (not row.matches_epochs(epochs)
                  or not row.matches_epochs(current_epochs(current, case_id))
                  or not observation_fresh(row, datetime.now(UTC))):
                code = "ARCHIVE_SOURCE_STALE"
                message = "This observation is stale. Replace it with a current read."
            else:
                ref = next(r for r in row.raw_output_refs if r.stream == "stdout")
                if 0 < ref.captured_bytes <= MAX_CAPTURE_BYTES:
                    usable.append(oid)
                    captures.append(ref)
                    continue
                message = "The stdout capture is empty or exceeds the search limit. Remove it."
            issues.append({"field_path": f"observations[{i}]", "reference": oid,
                           "code": code, "message": message, "stage": "HOST_ADMISSION"})
        if issues:
            raise SearchSourcesDenied(issues, usable)
        return tuple(captures)

    captures = sources_for(tx)
    options = re2.Options()
    options.literal = not proposal.regex
    options.case_sensitive = not proposal.ignore_case
    options.log_errors = False
    try:
        pattern = re2.compile(proposal.query.encode(), options=options)
    except re2.error as exc:
        raise tool_failure(
            "INVALID_REGEX", "query", "Use a valid RE2 pattern or set regex=false."
        ) from exc
    scan_limit = sum(ref.captured_bytes for ref in captures)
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
                or "page" not in result
                or "_search_windows" not in result
                or "archive_revision" not in result
            ):
                continue
            submitted = reply["tool_calls"][ordinal]["function"]["arguments"]
            try:
                previous = type(proposal).model_validate_json(submitted)
            except ValidationError:
                continue
            if previous.model_dump(exclude={"purpose"}) != proposal.model_dump(exclude={"purpose"}):
                continue
            if search_locator_current(tx, case_id, result):
                cached = result
                break
    quotas = {BudgetResource.EVIDENCE_ACCESS: 1}
    if cached is None:
        quotas[BudgetResource.ARCHIVE_SCAN_BYTES] = scan_limit
    reserve_tool(tx, case_id, quotas, lease)
    scanned = 0

    def account(count):
        nonlocal scanned
        if scanned + count > scan_limit:
            raise PermissionDenied("ARCHIVE_SCAN_BUDGET")
        scanned += count

    lines = []

    async def perform():
        if cached is not None:
            return cached
        archive = store.raw_outputs(case_id)
        sources, locations = [], []
        skip = (proposal.page - 1) * SEARCH_PAGE_SIZE
        for oid, ref in zip(proposal.observations, captures, strict=True):
            _, current = store.authorized_raw_ref(case, oid, "stdout")
            if current != ref:
                raise ContractViolation("EVIDENCE_FEEDBACK_ARCHIVE_CHANGED")
            before = archive.archive_stamp(ref.digest, ref.captured_bytes)
            data = archive.read_capture(ref.digest, ref.captured_bytes, account=account)
            if archive.archive_stamp(ref.digest, ref.captured_bytes) != before:
                raise ContractViolation("EVIDENCE_FEEDBACK_ARCHIVE_CHANGED")
            sources.append({
                "observation_id": oid, "stream": "stdout", "blob_digest": ref.digest,
                "archive_revision": sha256(dumps(before).encode()).hexdigest(),
                "scanned_range": [0, len(data)], "truncated": ref.truncated,
            })
            for left, right, begin, end in _matching_lines(data, pattern, proposal.regex):
                if skip:
                    skip -= 1
                    continue
                if len(locations) == SEARCH_PAGE_SIZE:
                    sources[-1]["scanned_range"][1] = right
                    return feedback(sources, locations, proposal, has_more=True)
                lines.append((begin, data[begin:end]))
                locations.append({
                    "match_range": [left, right],
                    "restore": {
                        "observation_id": oid, "line": data.count(b"\n", 0, begin) + 1,
                        "before": 1, "after": 1,
                    },
                })
        return feedback(sources, locations, proposal, has_more=False)

    def commit(fresh, value, error):
        used = {BudgetResource.EVIDENCE_ACCESS: 1}
        if cached is None:
            used[BudgetResource.ARCHIVE_SCAN_BYTES] = scanned
        settle_tool(fresh, case_id, lease, used)
        try:
            current = sources_for(fresh) == captures
        except SearchSourcesDenied:
            current = False
        if value is None or not current:
            return {"status": error or "ARCHIVE_SOURCE_STALE"}
        if not search_locator_current(fresh, case_id, value):
            return {"status": "ARCHIVE_SOURCE_STALE"}
        if cached is not None:
            return {**value, "status": "REUSED_QUERY"}
        refs = dict(zip(proposal.observations, captures, strict=True))
        return _attach_lines(fresh, case_id, actor, value, lines, refs)

    return perform, commit
