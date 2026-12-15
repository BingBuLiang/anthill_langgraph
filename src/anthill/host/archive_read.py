"""Authorize, meter and commit delivery of exact archive ranges."""

from datetime import UTC, datetime
from hashlib import sha256
from uuid import uuid4

from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.evidence.anchors import capture_for, substantive_text, verify_slice
from anthill.evidence.coverage import range_gaps
from anthill.evidence.pool import register_span
from anthill.evidence.raw_outputs import MAX_WINDOW_BYTES
from anthill.evidence.read_reuse import observation_fresh
from anthill.evidence.tools import (
    OBSERVATION_READ_ACTIONS,
    InspectEvidenceAction,
    ReadObservation,
)
from anthill.host.epochs import current_epochs
from anthill.host.evidence_access import authorized_stdout, delivered_archive_ranges
from anthill.host.history import delivery_receipt, raw_span_visible
from anthill.host.resources import BudgetResource


def inspect(tx, case_id, actor, args: InspectEvidenceAction, *, material, allow_text, charge):
    """Restore only the actor's own previously confirmed range under current read rights."""
    span = tx.span(case_id, args.ref)
    if not allow_text or not span or not delivery_receipt(tx, case_id, actor, args.ref):
        raise PermissionDenied("EVIDENCE_NOT_DELIVERED")
    source = tx.observation(case_id, span.observation_id)
    if not authorized_stdout(tx.get(case_id),source):
        raise PermissionDenied("EVIDENCE_UNAVAILABLE")
    raw = capture_for(source, span)
    charge(tx, case_id, BudgetResource.EVIDENCE_ACCESS)
    result = {
        "evidence_id": args.ref,
        "observation_id": span.observation_id,
        "stream": span.stream,
        "byte_range": [span.start_byte, span.end_byte],
    }
    if material(tx, case_id, args.ref):
        return {
            **result,
            "status": "CURRENT",
            "read": {
                "observation": span.observation_id,
                "byte_range": result["byte_range"],
            },
        }
    if source.matches_epochs(current_epochs(tx, case_id)) and observation_fresh(
        source, datetime.now(UTC)
    ):
        raise PermissionDenied("EVIDENCE_UNAVAILABLE")
    # Previously read bytes have no new model-raw charge. Archive verification is metered.
    revision, budget = tx.budget(case_id)
    key = f"historical:{uuid4().hex}"
    cost = {BudgetResource.ARCHIVE_SCAN_BYTES: raw.captured_bytes}
    budget.reserve(key, cost)
    data = (
        tx.raw_outputs(case_id)
        .read_range(
            raw.digest,
            raw.captured_bytes,
            span.start_byte,
            span.end_byte,
            account=lambda _: None,
        )
        .data
    )
    verify_slice(span, data)
    budget.commit(key, cost)
    tx.replace_budget(case_id, budget, expected_revision=revision)
    return {
        **result,
        "status": "HISTORICAL_ONLY",
        "text": data.decode(),
        "collected_at": source.collected_at.isoformat(),
        "current_citation": False,
    }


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
            projected.update(window_truncated=True, continuation={"observation": observation_id})
        elif expected_end is not None and end < expected_end:
            following = result.get("_next_window_end_byte")
            projected.update(
                window_truncated=True,
                continuation={
                    "observation": observation_id,
                    **({"byte_range": [end, following]} if following and following > end else {}),
                },
            )
        elif through < last and end < ref.captured_bytes:
            projected.update(
                window_truncated=True,
                continuation={
                    "observation": observation_id,
                    "lines": [through + 1, last],
                },
            )
        elif through < last:
            projected["guidance"] = "The capture ends before the last requested line."
    elif proposal.byte_range is None and end < ref.captured_bytes:
        projected["continuation"] = {"observation": observation_id}
    return projected


def _cached_window(tx, case_id, actor, observation_id, ref, bounds, selectors, stamp):
    """Reuse only an exact selection from an unchanged archive with an intact span."""
    for _, events in reversed(tx.history(case_id, actor)):
        hit = next(
            (
                result
                for event in reversed(events)
                if event["name"] in OBSERVATION_READ_ACTIONS | {"read_cli"}
                and isinstance(result := event.get("result"), dict)
                and "text" in result
                and result.get("observation_id") == observation_id
                and result.get("stream") == "stdout"
                and (
                    (
                        "byte_range" in selectors
                        and (result.get("start_byte"), result.get("end_byte")) == bounds
                    )
                    or ("line" in selectors and result.get("_archive_selectors") == selectors)
                )
                and result.get("material_ref")
                and result.get("_archive_digest") == ref.digest
                and tuple(result.get("_archive_stamp", ())) == stamp
            ),
            None,
        )
        if hit is None:
            continue
        span = tx.span(case_id, hit["material_ref"])
        if (
            span is None
            or span.blob_digest != ref.digest
            or sha256(hit["text"].encode()).hexdigest() != span.slice_digest
        ):
            raise ContractViolation("ARCHIVE_SOURCE_CHANGED")
        return hit
    return None


def _retain_window(tx, case, proposal: ReadObservation, value, ref, selectors, stamp) -> dict:
    """Decode the requested bytes and retain only a substantive, traceable span."""
    observation_id = proposal.observation
    stream = "stdout"
    data = value.data
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        if (
            proposal.byte_range is None
            and exc.reason == "unexpected end of data"
            and exc.start
            and value.end_byte < ref.captured_bytes
        ):
            data = data[: exc.start]
            text = data.decode("utf-8")
        else:
            return {
                "status": "FAILED",
                "reason_code": "ARCHIVE_INVALID_UTF8_RANGE",
                "errors": [
                    {
                        "field": "byte_range" if proposal.byte_range else "observation",
                        "code": "ARCHIVE_INVALID_UTF8_RANGE",
                        "guidance": "Align byte endpoints to UTF-8 characters or choose another range.",
                    }
                ],
            }
    feedback = {
        "text": text,
        "observation_id": observation_id,
        "stream": stream,
        "start_byte": value.start_byte,
        "end_byte": value.start_byte + len(data),
        "_archive_stamp": list(stamp),
        "_archive_selectors": selectors,
        "_archive_digest": ref.digest,
        "_selection_end_byte": value.selection_end_byte,
        "_next_window_end_byte": value.next_window_end_byte,
    }
    if len(data) > MAX_WINDOW_BYTES or text.encode() != data or not substantive_text(text):
        return {"status": "ARCHIVE_NO_SUBSTANTIVE_TEXT"}
    try:
        span = register_span(tx, case.case_id, observation_id, ref, value.start_byte, data)
    except ContractViolation as exc:
        if str(exc) == "SPAN_CONTENT_CONFLICT":
            return {"status": "FAILED", "reason_code": "SPAN_CONTENT_CONFLICT"}
        if str(exc) != "SPAN_RETENTION_LIMIT":
            raise
        return {
            "status": "SPAN_RETENTION_LIMIT",
            "guidance": "Use an already delivered span or another observation.",
        }
    feedback["material_ref"] = span.span_id
    feedback.update(
        captured_bytes=ref.captured_bytes,
        next_byte=feedback["end_byte"] if feedback["end_byte"] < ref.captured_bytes else None,
    )
    return feedback


def read_observation(
    tx,
    case_id,
    actor,
    proposal: ReadObservation,
    *,
    allow_model_raw_output,
    store,
    epochs,
    reserve,
    charge,
):
    """Prepare a verified window or reuse an exact, still-authorized prior read."""
    if not allow_model_raw_output or store is None:
        raise PermissionDenied("ARCHIVE_TEXT_DISABLED")
    case = tx.get(case_id)
    observation_id = proposal.observation
    stream = "stdout"
    row = tx.observation(case_id, observation_id)
    if not authorized_stdout(case,row):
        raise PermissionDenied("ARCHIVE_SOURCE_UNAVAILABLE")
    ref = next(item for item in row.raw_output_refs if item.stream == stream)
    if (
        not row.matches_epochs(epochs)
        or not row.matches_epochs(current_epochs(tx, case_id))
        or not observation_fresh(row, datetime.now(UTC))
    ):
        raise PermissionDenied("ARCHIVE_SOURCE_STALE")
    bounds = proposal.byte_range
    if bounds is None and proposal.lines is None:
        # Only confirmed intervals of this actor, stream and digest advance the read.
        gaps = range_gaps(
            (0, ref.captured_bytes),
            delivered_archive_ranges(tx, case_id, actor, observation_id, stream, ref.digest),
        )
        if not gaps:
            charge(tx, case_id, BudgetResource.EVIDENCE_ACCESS)

            async def no_unseen_text():
                return None

            def already_delivered(fresh, value, error):
                return {
                    "status": "ALL_OBSERVATION_TEXT_DELIVERED",
                    "observation_id": observation_id,
                    "guidance": "Use existing material or specify the lines or byte_range to restore.",
                }

            return no_unseen_text, already_delivered
        start, end = gaps[0]
        bounds = start, min(end, start + MAX_WINDOW_BYTES)
    if bounds is None:  # line selector, resolved by the archive reader
        bounds = (0, min(ref.captured_bytes, MAX_WINDOW_BYTES))
    if bounds[1] > ref.captured_bytes or bounds[1] - bounds[0] > MAX_WINDOW_BYTES:

        def invalid_range(fresh, value, error):
            return {
                "status": "ARCHIVE_RANGE_INVALID",
                "max_window_bytes": MAX_WINDOW_BYTES,
                "captured_bytes": ref.captured_bytes,
                "errors": [
                    {
                        "field": "byte_range",
                        "code": "ARCHIVE_RANGE_INVALID",
                        "guidance": "Use a half-open range within the capture and window limit.",
                    }
                ],
            }

        async def no_read():
            return None

        return no_read, invalid_range
    if proposal.lines is not None:
        selectors = proposal.line_selector()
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
            source == row
            and fresh.get(case_id).task == case.task
            and authorized_stdout(fresh.get(case_id), row)
            and row.matches_epochs(current_epochs(fresh, case_id))
            and observation_fresh(row, datetime.now(UTC))
            and unchanged
        )

    def visible_feedback(current_tx, result):
        pin = result.get("material_ref")
        if pin and raw_span_visible(current_tx, case_id, actor, pin):
            return {
                "status": "ALREADY_VISIBLE",
                "material_ref": pin,
                "observation_id": observation_id,
                "stream": stream,
                "start_byte": result["start_byte"],
                "end_byte": result["end_byte"],
                "captured_bytes": ref.captured_bytes,
                "next_byte": result["end_byte"]
                if result["end_byte"] < ref.captured_bytes
                else None,
                **{
                    key: result[key]
                    for key in (
                        "byte_range",
                        "requested_lines",
                        "lines_read",
                        "window_truncated",
                        "continuation",
                    )
                    if key in result
                },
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
            if event["kind"] == "action"
            and event["actor"] == actor
            and event["name"] in OBSERVATION_READ_ACTIONS | {"read_cli"}
            and event["outcome"] == "EXECUTED"
            and isinstance(result := event.get("result"), dict)
            and result.get("_archive_digest") == ref.digest
            and result.get("observation_id") == observation_id
            and result.get("stream") == stream
        ]
        return sum(b - a for a, b in range_gaps(interval, restored))

    upper = (0, ref.captured_bytes) if proposal.lines is not None else bounds
    quotas = {
        BudgetResource.EVIDENCE_ACCESS: 1,
        BudgetResource.ARCHIVE_SCAN_BYTES: ref.captured_bytes,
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
            ledger.commit(
                lease,
                {
                    BudgetResource.EVIDENCE_ACCESS: 1,
                    BudgetResource.ARCHIVE_SCAN_BYTES: scanned,
                    **({BudgetResource.MODEL_RAW_BYTES: raw_bytes} if raw_bytes else {}),
                },
            )
            fresh.replace_budget(case_id, ledger, expected_revision=revision)

        if value is None or error or not current(fresh):
            settle(0)
            return {"status": error or "ARCHIVE_SOURCE_STALE"}
        feedback = _retain_window(fresh, case, proposal, value, ref, selectors, stamp)
        if "material_ref" not in feedback:
            settle(0)
            return feedback
        settle(new_bytes(fresh, (feedback["start_byte"], feedback["end_byte"])))
        projected = _public_window(feedback, proposal, ref)
        return visible_feedback(fresh, projected) or projected

    return run, commit
