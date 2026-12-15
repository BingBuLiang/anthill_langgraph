"""Inspect current facts and retrieve verified observation text under Host grants."""

from hashlib import sha256
from json import dumps
from uuid import uuid4

from pydantic import ValidationError

from anthill.contracts.errors import ContractViolation, DomainError, PermissionDenied
from anthill.evidence.capture import capture_within_projection
from anthill.evidence.coverage import range_gaps
from anthill.evidence.excerpts import EvidenceSpan
from anthill.evidence.observation_records import ObservationRecord, RawOutputRef
from anthill.evidence.proposals import (
    OBSERVATION_READ_ACTIONS,
    OBSERVATION_SEARCH_ACTIONS,
    InspectEvidenceAction,
    ReadObservation,
    SearchObservations,
    compile_read_observation,
    compile_search_observations,
)
from anthill.evidence.receipts import Receipt, _substantive_text, retained_span_id
from anthill.evidence.requests import SearchEvidenceAction
from anthill.evidence.status import ObservationStatus
from anthill.host.resources import BudgetResource
from anthill.network.raw_outputs import MAX_CAPTURE_BYTES, MAX_WINDOW_BYTES
from anthill.network.reads import READ_CLI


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


def _span(case, actor: str, observation_id: str, raw: RawOutputRef, start: int,
          data: bytes, epochs, lease: str) -> EvidenceSpan:
    digest = sha256(data).hexdigest()
    receipt = Receipt(case.case_id, observation_id, "stdout", start, start + len(data),
                      raw.digest, digest, raw, "CURRENT", tuple(epochs.model_dump().values()),
                      case.task.revision)
    return EvidenceSpan(
        span_id=retained_span_id(receipt), observation_id=observation_id, stream="stdout",
        start_byte=receipt.start, end_byte=receipt.end, blob_digest=raw.digest,
        slice_digest=digest, retained_by=actor, receipt_id=lease,
    )


def inspect(tx, case_id, actor, args: InspectEvidenceAction, *,
            material, evidence_source, epochs, charge) -> dict:
    """Resolve a fact against the current epochs before charging for access."""
    ref = args.ref
    if ref.startswith("obs:"):
        raise PermissionDenied("OBSERVATION_REQUIRES_OBSERVATION_TOOL")
    if ref.startswith("span:"):
        # This is a type error, regardless of whether the supplied Span exists.
        raise PermissionDenied("EXCERPT_REQUIRES_AUTHORIZED_ARCHIVE")
    if not (pin := material(tx, case_id, ref)):
        raise PermissionDenied("EVIDENCE_UNAVAILABLE")
    row, _, span = evidence_source(tx, case_id, pin, epochs=epochs)
    if span:
        raise PermissionDenied("EXCERPT_REQUIRES_AUTHORIZED_ARCHIVE")
    charge(tx, case_id, BudgetResource.EVIDENCE_ACCESS)
    return {"material_ref": pin, "evidence": row.model_dump(mode="json")}


def prepare_archive_search(tx, case_id, actor, proposal: SearchObservations, *,
                           store, allow_text, epochs, reserve, check, search_locator_current):
    """Prepare a verified literal locator page; it is not delivery of raw evidence."""
    selection = compile_search_observations(proposal)
    if store is None or not allow_text:
        raise PermissionDenied("ARCHIVE_TEXT_DISABLED")

    def source(current, oid):
        case = current.get(case_id)
        row = current.observation(case_id, oid)
        if (row is None or row.status != "SUCCEEDED" or row.request is None or not row.matches_request(row.request)
                or not capture_within_projection(row)):
            raise PermissionDenied("ARCHIVE_SOURCE_UNAVAILABLE")
        check(case.task, row.request)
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


def cli_stdout(tx, case_id, actor, observation: ObservationRecord, result: dict, *,
               allow_model_raw_output, store,
               epochs, material, authorize_observation, delivered_ranges, raw_span_visible) -> dict:
    """Publish an authorized first stdout window using the existing span contract."""
    if observation.operation != READ_CLI:
        return result
    if cli_status := observation.payload.get("cli_status"):
        result = {**result, "cli_status": cli_status}
    if not allow_model_raw_output or store is None:
        return result
    result = {key: value for key, value in result.items() if key != "archived_stdout"}
    case = tx.get(case_id)
    oid = observation.observation_id
    raw = next((item for item in observation.raw_output_refs if item.stream == "stdout"), None)
    def unavailable(code):
        return {**result, "raw_delivery": code}
    if (observation.status != ObservationStatus.SUCCEEDED
            or observation.raw_archive_status != "AVAILABLE"
            or not authorize_observation(case.task, observation)
            or not capture_within_projection(observation)
            or tx.invalidations(case_id, f"ev:{oid}:raw-cli")
            or any(value is not None and observation.payload.get(key) != value
                   for key, value in epochs.model_dump().items())
            or raw is None):
        return unavailable("ARCHIVE_SOURCE_UNAVAILABLE")
    if not raw.captured_bytes:
        return unavailable("EMPTY_STDOUT")
    end = min(raw.captured_bytes, MAX_WINDOW_BYTES)
    # Reuse verified prior windows without charging new raw bytes or rereading the archive.
    for _, events in reversed(tx.history(case_id, actor)):
        for event in reversed(events):
            old = event.get("result")
            if (event["name"] not in OBSERVATION_READ_ACTIONS | {"read_cli"}
                    or not isinstance(old, dict) or old.get("observation_id") != oid
                    or old.get("start_byte") != 0 or old.get("end_byte") != end
                    or not old.get("material_ref")):
                continue
            if "text" in old and verified_restore(tx, case_id, old, material) is not None:
                visible = raw_span_visible(tx, case_id, actor, old["material_ref"])
                fields = ("stream", "start_byte", "end_byte", "material_ref")
                if not visible:
                    fields += ("text", "_archive_digest", "_archive_stamp")
                return {**result, **{key: old[key] for key in fields},
                        "raw_delivery": "ALREADY_VISIBLE" if visible else "ATTACHED",
                        "captured_bytes": raw.captured_bytes,
                        "next_byte": end if end < raw.captured_bytes else None}
    revision, budget = tx.budget(case_id)
    prior = delivered_ranges(tx, case_id, actor, oid, "stdout", raw.digest)
    required = sum(b-a for a, b in range_gaps((0, end), prior))
    if (budget.available(BudgetResource.ARCHIVE_SCAN_BYTES) < raw.captured_bytes
            or budget.available(BudgetResource.MODEL_RAW_BYTES) < required):
        return unavailable("ARCHIVE_DELIVERY_BUDGET")
    archive = store.raw_outputs(case_id)
    scanned = 0
    def account(count):
        nonlocal scanned
        scanned += count
    lease = f"read-stdout:{actor}:{uuid4().hex}"
    quotas = {BudgetResource.ARCHIVE_SCAN_BYTES: raw.captured_bytes}
    if required:
        quotas[BudgetResource.MODEL_RAW_BYTES] = required
    budget.reserve(lease, quotas)
    delivered = 0
    try:
        stamp = archive.archive_stamp(raw.digest, raw.captured_bytes)
        data = archive.read_range(raw.digest, raw.captured_bytes, 0, end, account=account).data
        if archive.archive_stamp(raw.digest, raw.captured_bytes) != stamp:
            return unavailable("ARCHIVE_SOURCE_UNAVAILABLE")
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            if end < raw.captured_bytes and exc.reason == "unexpected end of data":
                data = data[:exc.start]
                text = data.decode("utf-8")
                end = len(data)
            else:
                return unavailable("ARCHIVE_INVALID_UTF8_RANGE")
        if not _substantive_text(text):
            return unavailable("ARCHIVE_NO_SUBSTANTIVE_TEXT")
        span = _span(case, actor, oid, raw, 0, data, epochs, lease)
        tx.retain_span(case_id, span)
        if material(tx, case_id, span.span_id) != span.span_id:
            return unavailable("ARCHIVE_SOURCE_UNAVAILABLE")
        delivered = sum(b-a for a, b in range_gaps((0, end), prior))
        return {**result, "text": text, "stream": "stdout", "start_byte": 0,
                "end_byte": end, "material_ref": span.span_id, "_archive_digest": raw.digest,
                "_archive_stamp": list(stamp), "raw_delivery": "ATTACHED", "captured_bytes": raw.captured_bytes,
                "next_byte": end if end < raw.captured_bytes else None}
    except DomainError:
        return unavailable("ARCHIVE_DELIVERY_UNAVAILABLE")
    finally:
        budget.commit(lease, {BudgetResource.ARCHIVE_SCAN_BYTES: scanned,
                              **({BudgetResource.MODEL_RAW_BYTES: delivered} if delivered else {})})
        tx.replace_budget(case_id, budget, expected_revision=revision)


def _public_window(result: dict, proposal: ReadObservation, ref) -> dict:
    """Express continuation against the original selection, including partial UTF-8 windows."""
    observation_id = result["observation_id"]
    projected = dict(result)
    projected["status"] = "OK"
    start, end = result["start_byte"], result["end_byte"]
    projected["byte_range"] = [start, end]
    projected.pop("continuation", None)
    projected.pop("window_truncated", None)
    projected.pop("requested_lines", None)
    projected.pop("lines_read", None)
    if proposal.lines is not None:
        first, last = proposal.lines
        body = result["text"]
        through = first + body.count("\n") - int(body.endswith("\n"))
        projected.update(requested_lines=[first, last], lines_read=[first, through])
        expected_end = result.get("_selection_end_byte")
        # Old cached line results did not record the original selection end.
        if expected_end is None and end - start == MAX_WINDOW_BYTES:
            projected.update(window_truncated=True,
                             continuation={"observation": observation_id})
        elif expected_end is not None and end < expected_end:
            following = result.get("_next_window_end_byte")
            projected.update(window_truncated=True, continuation={
                "observation": observation_id,
                **({"byte_range": [end, following]} if following and following > end else {}),
            })
        elif through < last and end < ref.captured_bytes:
            projected.update(window_truncated=True, continuation={
                "observation": observation_id, "lines": [through + 1, last],
            })
        elif through < last:
            projected["guidance"] = "The capture ends before the last requested line."
    elif proposal.byte_range is None and end < ref.captured_bytes:
        projected["continuation"] = {"observation": observation_id}
    return projected


def _cached_window(tx, case_id, actor, observation_id, ref, bounds, selectors, stamp):
    """Reuse only an exact selection from an unchanged archive with an intact span."""
    for _, events in reversed(tx.history(case_id, actor)):
        hit = next((
            result for event in reversed(events) if event["name"] in OBSERVATION_READ_ACTIONS | {"read_cli"}
            and isinstance(result := event.get("result"), dict)
            and "text" in result
            and result.get("observation_id") == observation_id
            and result.get("stream") == "stdout"
            and (
                ("byte_range" in selectors and (result.get("start_byte"), result.get("end_byte")) == bounds)
                or ("line" in selectors and result.get("_archive_selectors") == selectors)
            )
            and result.get("material_ref") and result.get("_archive_digest") == ref.digest
            and tuple(result.get("_archive_stamp", ())) == stamp
        ), None)
        if hit is None:
            continue
        span = tx.span(case_id, hit["material_ref"])
        if (span is None or span.blob_digest != ref.digest
                or sha256(hit["text"].encode()).hexdigest() != span.slice_digest):
            raise ContractViolation("ARCHIVE_SOURCE_CHANGED")
        return hit
    return None


def _retain_window(tx, case, actor, proposal: ReadObservation, value, ref, epochs,
                   lease, selectors, stamp) -> dict:
    """Decode the requested bytes and retain only a substantive, traceable span."""
    observation_id = proposal.observation
    stream = "stdout"
    data = value.data
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        if (proposal.byte_range is None and exc.reason == "unexpected end of data"
                and exc.start and value.end_byte < ref.captured_bytes):
            data = data[:exc.start]
            text = data.decode("utf-8")
        else:
            return {"status": "FAILED", "reason_code": "ARCHIVE_INVALID_UTF8_RANGE",
                    "errors": [{"field": "byte_range" if proposal.byte_range else "observation",
                                "code": "ARCHIVE_INVALID_UTF8_RANGE",
                                "guidance": "Align byte endpoints to UTF-8 characters or choose another range."}]}
    feedback = {"text": text, "observation_id": observation_id, "stream": stream,
                "start_byte": value.start_byte, "end_byte": value.start_byte + len(data),
                "_archive_stamp": list(stamp), "_archive_selectors": selectors,
                "_archive_digest": ref.digest, "_selection_end_byte": value.selection_end_byte,
                "_next_window_end_byte": value.next_window_end_byte}
    if len(data) > MAX_WINDOW_BYTES or text.encode() != data or not _substantive_text(text):
        return {"status": "ARCHIVE_NO_SUBSTANTIVE_TEXT"}
    span = _span(case, actor, observation_id, ref, value.start_byte, data, epochs, lease)
    try:
        tx.retain_span(case.case_id, span)
    except ContractViolation as exc:
        if str(exc).startswith("conflicting span ID:"):
            return {"status": "FAILED", "reason_code": "SPAN_CONTENT_CONFLICT"}
        if str(exc) != "SPAN_RETENTION_LIMIT":
            raise
        return {"status": "SPAN_RETENTION_LIMIT",
                "guidance": "Use an already delivered span or another observation."}
    feedback["material_ref"] = span.span_id
    feedback.update(captured_bytes=ref.captured_bytes,
                    next_byte=feedback["end_byte"] if feedback["end_byte"] < ref.captured_bytes else None)
    return feedback


def read_observation(tx, case_id, actor, proposal: ReadObservation, *, allow_model_raw_output, store,
                     epochs, authorize_observation, delivered_ranges, raw_span_visible, reserve, charge):
    """Prepare a verified window or reuse an exact, still-authorized prior read."""
    selection = compile_read_observation(proposal)
    if not allow_model_raw_output or store is None:
        raise PermissionDenied("ARCHIVE_TEXT_DISABLED")
    case = tx.get(case_id)
    observation_id = selection.observation_id
    stream = "stdout"
    row = tx.observation(case_id, observation_id)
    if not row or not authorize_observation(case.task, row) or not capture_within_projection(row):
        raise PermissionDenied("ARCHIVE_SOURCE_UNAVAILABLE")
    ref = next((item for item in row.raw_output_refs if item.stream == stream), None)
    if ref is None or not ref.captured_bytes or row.status != "SUCCEEDED":
        raise PermissionDenied("ARCHIVE_SOURCE_UNAVAILABLE")
    if tx.invalidations(case_id, f"ev:{observation_id}:raw-cli") or any(
        value is not None and row.payload.get(name) != value
        for name, value in epochs.model_dump().items()
    ):
        raise PermissionDenied("ARCHIVE_SOURCE_STALE")
    bounds = selection.byte_range
    if bounds is None and selection.line is None:
        # Only confirmed intervals of this actor, stream and digest advance the read.
        gaps = range_gaps(
            (0, ref.captured_bytes),
            delivered_ranges(tx, case_id, actor, observation_id, stream, ref.digest),
        )
        if not gaps:
            charge(tx, case_id, BudgetResource.EVIDENCE_ACCESS)

            async def no_unseen_text():
                return None

            def already_delivered(fresh, value, error):
                return {
                    "status": "ALL_OBSERVATION_TEXT_DELIVERED", "observation_id": observation_id,
                    "guidance": "Use existing material or specify the lines or byte_range to restore.",
                }

            return no_unseen_text, already_delivered
        start, end = gaps[0]
        bounds = start, min(end, start + MAX_WINDOW_BYTES)
    if bounds is None:  # line selector, resolved by the archive reader
        bounds = (0, min(ref.captured_bytes, MAX_WINDOW_BYTES))
    if bounds[1] > ref.captured_bytes or bounds[1] - bounds[0] > MAX_WINDOW_BYTES:
        def invalid_range(fresh, value, error):
            return {"status": "ARCHIVE_RANGE_INVALID", "max_window_bytes": MAX_WINDOW_BYTES,
                    "captured_bytes": ref.captured_bytes, "errors": [{
                        "field": "byte_range", "code": "ARCHIVE_RANGE_INVALID",
                        "guidance": "Use a half-open range within the capture and window limit.",
                    }]}
        async def no_read():
            return None
        return no_read, invalid_range
    if selection.line is not None:
        selectors = dict(line=selection.line, before=selection.before, after=selection.after)
    else:
        selectors = dict(byte_range=bounds)
    read_raw_output = store.read_raw_output
    archive = store.raw_outputs(case_id)
    stamp = tuple(archive.archive_stamp(ref.digest, ref.captured_bytes))

    def current(fresh):
        source = fresh.observation(case_id, observation_id)
        try:
            unchanged = archive.archive_stamp(ref.digest, ref.captured_bytes) == stamp
        except ContractViolation:
            return False
        return (
            source == row and fresh.get(case_id).task == case.task
            and authorize_observation(fresh.get(case_id).task, row)
            and not fresh.invalidations(case_id, f"ev:{observation_id}:raw-cli")
            and unchanged
        )

    def visible_feedback(current_tx, result):
        pin = result.get("material_ref")
        if pin and raw_span_visible(current_tx, case_id, actor, pin):
            return {
                "status": "ALREADY_VISIBLE", "material_ref": pin,
                "observation_id": observation_id, "stream": stream,
                "start_byte": result["start_byte"], "end_byte": result["end_byte"],
                "captured_bytes": ref.captured_bytes,
                "next_byte": result["end_byte"] if result["end_byte"] < ref.captured_bytes else None,
                **{key: result[key] for key in ("byte_range", "requested_lines", "lines_read",
                                                  "window_truncated", "continuation") if key in result},
                "guidance": "Use the existing material. This read produced no new text.",
            }
        return None

    hit = _cached_window(tx, case_id, actor, observation_id, ref, bounds, selectors, stamp)
    if hit is not None:
        charge(tx, case_id, BudgetResource.EVIDENCE_ACCESS)

        async def reuse(result=hit):
            return result

        def commit_reuse(fresh, value, error):
            if error:
                return {"status": error}
            if not current(fresh):
                raise ContractViolation("ARCHIVE_SOURCE_CHANGED")
            projected = _public_window(value, proposal, ref)
            return visible_feedback(fresh, projected) or {**projected, "reused": True}

        return reuse, commit_reuse
    lease = f"archive:{actor}:{uuid4().hex}"

    def new_bytes(current_tx, interval):
        # Include earlier actions of this still-open turn, even before SDK delivery.
        restored = [
            (result["start_byte"], result["end_byte"], "")
            for event in current_tx.diagnosis_events(case_id)
            if event["kind"] == "action" and event["actor"] == actor
            and event["name"] in OBSERVATION_READ_ACTIONS | {"read_cli"} and event["outcome"] == "EXECUTED"
            and isinstance(result := event.get("result"), dict)
            and result.get("_archive_digest") == ref.digest
            and result.get("observation_id") == observation_id and result.get("stream") == stream
        ]
        return sum(b - a for a, b in range_gaps(interval, restored))

    upper = (0, ref.captured_bytes) if selection.line is not None else bounds
    quotas = {
        BudgetResource.EVIDENCE_ACCESS: 1, BudgetResource.ARCHIVE_SCAN_BYTES: ref.captured_bytes,
    }
    if required := min(MAX_WINDOW_BYTES, new_bytes(tx, upper)):
        quotas[BudgetResource.MODEL_RAW_BYTES] = required
    reserve(tx, case_id, quotas, lease)
    scanned = 0

    def account(count):
        nonlocal scanned
        if scanned + count > ref.captured_bytes:
            raise PermissionDenied("ARCHIVE_SCAN_BUDGET")
        scanned += count

    async def run():
        value = read_raw_output(case, observation_id, stream, account=account, **selectors)
        if archive.archive_stamp(ref.digest, ref.captured_bytes) != stamp:
            raise ContractViolation("ARCHIVE_SOURCE_CHANGED")
        return value

    def commit(fresh, value, error):
        revision, ledger = fresh.budget(case_id)

        def settle(raw_bytes):
            ledger.commit(lease, {
                BudgetResource.EVIDENCE_ACCESS: 1, BudgetResource.ARCHIVE_SCAN_BYTES: scanned,
                **({BudgetResource.MODEL_RAW_BYTES: raw_bytes} if raw_bytes else {}),
            })
            fresh.replace_budget(case_id, ledger, expected_revision=revision)

        if value is None or error or not current(fresh):
            settle(0)
            return {"status": error or "ARCHIVE_SOURCE_STALE"}
        feedback = _retain_window(fresh, case, actor, proposal, value, ref, epochs, lease, selectors, stamp)
        if "material_ref" not in feedback:
            settle(0)
            return feedback
        settle(new_bytes(fresh, (feedback["start_byte"], feedback["end_byte"])))
        projected = _public_window(feedback, proposal, ref)
        return visible_feedback(fresh, projected) or projected
    return run, commit
