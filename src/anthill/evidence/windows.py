"""Exact window selection, reuse and span retention."""

from hashlib import sha256
from uuid import uuid4

from anthill.contracts.errors import ContractViolation, DomainError
from anthill.evidence.anchors import substantive_text
from anthill.evidence.coverage import range_gaps
from anthill.evidence.observations import OBSERVATION_READ_ACTIONS
from anthill.evidence.pool import register_span
from anthill.evidence.raw_outputs import MAX_WINDOW_BYTES
from anthill.evidence.sources import delivered_archive_ranges
from anthill.host.budget import BudgetResource


def public_window(result: dict, proposal, ref) -> dict:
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


def cached_window(tx, case_id, actor, observation_id, ref, bounds, selectors, stamp):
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
        # A first CLI window includes the original network execution metadata.
        # An archive restore reuses only its verified window, never that request.
        return {key: value for key, value in hit.items() if key.startswith("_") or key in {
            "text", "observation_id", "stream", "start_byte", "end_byte", "material_ref",
            "captured_bytes", "next_byte",
        }}
    return None


def retain_window(tx, case, proposal, value, ref, selectors, stamp) -> dict:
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
        raise
    feedback["material_ref"] = span.span_id
    feedback.update(
        captured_bytes=ref.captured_bytes,
        next_byte=feedback["end_byte"] if feedback["end_byte"] < ref.captured_bytes else None,
    )
    return feedback


def first_window(tx, case_id, actor, oid, raw, end, store, material):
    """Meter and anchor a first CLI window. A prepared window is not a receipt."""
    revision, budget = tx.budget(case_id)
    prior = delivered_archive_ranges(tx, case_id, actor, oid, "stdout", raw.digest)
    required = sum(b - a for a, b in range_gaps((0, end), prior))
    if (
        budget.available(BudgetResource.ARCHIVE_SCAN_BYTES) < raw.captured_bytes
        or budget.available(BudgetResource.MODEL_RAW_BYTES) < required
    ):
        return {"raw_delivery": "ARCHIVE_DELIVERY_BUDGET"}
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
            return {"raw_delivery": "ARCHIVE_SOURCE_UNAVAILABLE"}
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            if end < raw.captured_bytes and exc.reason == "unexpected end of data":
                data = data[: exc.start]
                text = data.decode("utf-8")
                end = len(data)
            else:
                return {"raw_delivery": "ARCHIVE_INVALID_UTF8_RANGE"}
        if not substantive_text(text):
            return {"raw_delivery": "ARCHIVE_NO_SUBSTANTIVE_TEXT"}
        span = register_span(tx, case_id, oid, raw, 0, data)
        if material(tx, case_id, span.span_id) != span.span_id:
            return {"raw_delivery": "ARCHIVE_SOURCE_UNAVAILABLE"}
        delivered = sum(b - a for a, b in range_gaps((0, end), prior))
        return {
            "text": text,
            "stream": "stdout",
            "start_byte": 0,
            "end_byte": end,
            "material_ref": span.span_id,
            "_archive_digest": raw.digest,
            "_archive_stamp": list(stamp),
            "raw_delivery": "ATTACHED",
            "captured_bytes": raw.captured_bytes,
            "next_byte": end if end < raw.captured_bytes else None,
        }
    except DomainError:
        return {"raw_delivery": "ARCHIVE_DELIVERY_UNAVAILABLE"}
    finally:
        budget.commit(
            lease,
            {
                BudgetResource.ARCHIVE_SCAN_BYTES: scanned,
                **({BudgetResource.MODEL_RAW_BYTES: delivered} if delivered else {}),
            },
        )
        tx.replace_budget(case_id, budget, expected_revision=revision)


def new_bytes(current_tx, case_id, actor, observation_id, ref, interval):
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
        and result.get("stream") == ref.stream
    ]
    return sum(b - a for a, b in range_gaps(interval, restored))
