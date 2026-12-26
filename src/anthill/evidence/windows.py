"""Exact observation window selection, reuse and delivery metadata."""

from hashlib import sha256
from uuid import uuid4

from anthill.contracts.errors import ContractViolation, DomainError
from anthill.evidence.anchors import substantive_text, window_ref
from anthill.evidence.coverage import range_gaps
from anthill.evidence.observations import OBSERVATION_READ_ACTIONS
from anthill.evidence.raw_outputs import OBSERVATION_WINDOW_BYTES
from anthill.evidence.sources import delivered_archive_ranges, evidence_coordinates
from anthill.host.budget import BudgetResource
from anthill.host.policy import authorize_raw_stream


def delivered_before(tx, case_id, actor, window):
    """A prior receipt, not a cache hit, establishes whether these bytes are new."""
    prior = delivered_archive_ranges(
        tx, case_id, actor, window["observation_id"], window["stream"], window["_archive_digest"]
    )
    return not range_gaps((window["start_byte"], window["end_byte"]), prior)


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
    if proposal.lines is not None:
        first, last = proposal.lines
        body = result["text"]
        through = first + body.count("\n") - int(body.endswith("\n"))
        projected.update(requested_lines=[first, last], lines_read=[first, through])
        limit = result["_selection_end_byte"]
        if end < limit:
            projected["window_truncated"] = True
            # A subsequent byte call has no knowledge of the original line selector.
            if limit < ref.captured_bytes:
                projected["guidance"] = f"Stop byte continuations at offset {limit} (exclusive)."
        elif through < last:
            projected["guidance"] = "The capture ends before the last requested line."
    following = result.get("_next_window_end_byte")
    if following and (proposal.lines or end - start >= OBSERVATION_WINDOW_BYTES - 3):
        projected["continuation"] = {"observation": observation_id, "byte_range": [end, following]}
        if proposal.byte_range is not None:
            projected["guidance"] = (
                "Requested bytes complete. Continue only for more archive content, "
                "respecting any earlier stop offset."
            )
    return projected


def cached_window(tx, case_id, actor, observation_id, ref, bounds, selectors, stamp, *,
                  first=False):
    """Reuse only an exact selection from an unchanged archive with an intact span."""
    def matches(result):
        saved = result.get("_archive_selectors", {})
        if "line" in selectors:
            limit = result.get("_selection_end_byte")
            if saved != selectors or limit is None:
                return False
            # A truncated legacy 8 KiB line page cannot satisfy a 32 KiB request.
            return result["end_byte"] == limit or (
                result["end_byte"] - result["start_byte"] >= OBSERVATION_WINDOW_BYTES - 3
                and result.get("_next_window_end_byte") is not None
            )
        # A default first page may have backed up to a UTF-8 boundary. Never
        # use that shorter slice to satisfy an explicit misaligned byte range.
        if (result.get("start_byte"), result.get("end_byte")) != bounds:
            if not first or saved.get("byte_range") != list(bounds):
                return False
        # Older full pages and line-limited pages lack a reliable byte successor.
        if bounds[1] < ref.captured_bytes and bounds[1] - bounds[0] >= OBSERVATION_WINDOW_BYTES - 3:
            if result.get("_selection_end_byte") is not None:
                return False
            if bounds[1] - bounds[0] == OBSERVATION_WINDOW_BYTES:
                return bool(result.get("_next_window_end_byte"))
            return "_next_window_end_byte" in result
        return True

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
                and matches(result)
                and result.get("material_ref")
                and result.get("_archive_digest") == ref.digest
                and tuple(result.get("_archive_stamp", ())) == stamp
            ),
            None,
        )
        if hit is None:
            continue
        source = tx.observation(case_id, observation_id)
        if (hit.get("_source_digest") != sha256(source.model_dump_json().encode()).hexdigest()
                or hit.get("_slice_digest") != sha256(hit["text"].encode()).hexdigest()):
            raise ContractViolation("ARCHIVE_SOURCE_CHANGED")
        # A first CLI window includes the original network execution metadata.
        # An archive restore reuses only its verified window, never that request.
        return {key: value for key, value in hit.items() if key.startswith("_") or key in {
            "text", "observation_id", "stream", "start_byte", "end_byte", "material_ref",
            "captured_bytes", "next_byte", "lines_read",
        }}
    return None


def window_metadata(tx, case_id, oid, data, start, first):
    source = tx.observation(case_id, oid)
    return {
        "material_ref": window_ref(oid, start, start + len(data)),
        "_source_digest": sha256(source.model_dump_json().encode()).hexdigest(),
        "_slice_digest": sha256(data).hexdigest(),
        "lines_read": [first, first + data.count(b"\n") - int(data.endswith(b"\n"))],
    }


def retain_window(tx, case, proposal, value, ref, selectors, stamp) -> dict:
    """Keep every nonempty slice, including a page containing only a trailing newline."""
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
    if not data or len(data) > OBSERVATION_WINDOW_BYTES or text.encode() != data:
        return {"status": "ARCHIVE_NO_SUBSTANTIVE_TEXT"}
    feedback.update(window_metadata(tx, case.case_id, observation_id, data, value.start_byte,
                                    value.start_line or 1))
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
        window = archive.read_range(raw.digest, raw.captured_bytes, 0, end, account=account)
        data = window.data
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
        delivered = sum(b - a for a, b in range_gaps((0, end), prior))
        return {
            "text": text,
            "stream": "stdout",
            "start_byte": 0,
            "end_byte": end,
            **window_metadata(tx, case_id, oid, data, 0, 1),
            "_next_window_end_byte": window.next_window_end_byte,
            "_archive_selectors": {"byte_range": [0, window.end_byte]},
            "_archive_digest": raw.digest,
            "_archive_stamp": list(stamp),
            "raw_delivery": "ATTACHED",
            "_redelivered": delivered == 0,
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


def metered_ranges(tx, case_id, actor, observation_id, ref):
    """Account for earlier reserved bytes, including this turn. Never grant delivery."""
    prior = delivered_archive_ranges(tx, case_id, actor, observation_id, ref.stream, ref.digest)
    for _, event in tx.actor_events(case_id, actor, kinds=("action",)):
        facts = event.get("runtime_facts") or {}
        if event["outcome"] != "EXECUTED":
            continue
        for pin in facts.get("created_refs", ()):
            span = tx.span(case_id, pin)
            if span and span.observation_id == observation_id and span.stream == ref.stream:
                _, _, raw, start, end = evidence_coordinates(tx, case_id, pin)
                if raw == ref:
                    prior.append((start, end, ""))
        if (facts.get("observation_id") == observation_id and facts.get("material_ref")
                and facts.get("_archive_digest") == ref.digest
                and facts.get("stream") == ref.stream):
            prior.append((facts["start_byte"], facts["end_byte"], ""))
        result = event.get("result")
        if not isinstance(result, dict):
            continue
        for window in result.get("_search_windows", ()):
            if (window["observation_id"] == observation_id
                    and window["_archive_digest"] == ref.digest):
                prior.append((window["start_byte"], window["end_byte"], ""))
        if result.get("observation_id") != observation_id:
            continue
        if (event["name"] in OBSERVATION_READ_ACTIONS | {"read_cli"}
                and result.get("_archive_digest") == ref.digest
                and result.get("stream") == ref.stream):
            prior.append((result["start_byte"], result["end_byte"], ""))
    return prior


def new_bytes(tx, case_id, actor, observation_id, ref, interval):
    prior = metered_ranges(tx, case_id, actor, observation_id, ref)
    return sum(b - a for a, b in range_gaps(interval, prior))
